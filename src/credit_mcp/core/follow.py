"""The follow channel: one long-lived ``credit.remote follow`` per host while any running run has a consumer.

- Membership is a desired set of run ids, changed with ``set_runs``; the channel sends ``add``/``remove`` control
  messages, and closes its stdin (the remote exits on EOF) when the set empties.
- Every (re)open first syncs those runs (CONTRACTS "Sync and follow"), then starts from the stored cursors, so a
  reconnect after a drop or a laptop sleep has no gaps (and dedupe on ``(run_id, file, off)`` means no duplicates).
- Frames are read by one task into a queue; the applier drains whatever has accumulated and applies it in one
  cache transaction, refreshing each touched run's snapshot once (coalescing).
- No frame and no ping for ``dead_after_s`` (45 s) means the stream is dead: kill it and reconnect with backoff.
- ``connection.changed`` ``{host, status}`` is emitted on transitions: ``connected``, ``reconnecting``,
  ``needs_login``, ``unreachable``, ``closed``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from ..service_api import ServiceError
from .remote import RemoteClient
from .sync import SyncEngine
from .transport import Stream, TransportError

log = logging.getLogger(__name__)

DEAD_AFTER_S = 45.0
FOLLOW_LOG_TAIL_BYTES = 16384
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 60.0
MAX_BATCH = 200


class FollowChannel:
    def __init__(
        self,
        host: str,
        remote: RemoteClient,
        engine: SyncEngine,
        interval_s: float = 2.0,
        dead_after_s: float = DEAD_AFTER_S,
        backoff_min_s: float = BACKOFF_MIN_S,
        backoff_max_s: float = BACKOFF_MAX_S,
    ):
        self.host = host
        self.remote = remote
        self.engine = engine
        self.cache = engine.cache
        self.interval_s = interval_s
        self.dead_after_s = dead_after_s
        self.backoff_min_s = backoff_min_s
        self.backoff_max_s = backoff_max_s
        self.desired: set[str] = set()
        self.active: set[str] = set()  # runs the open stream is following
        self.status = "closed"
        self.last_frame_at: float | None = None
        self.frames = 0
        self.opens = 0
        self._changed = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stream: Stream | None = None
        self._closing = False
        self._healthy = False

    # ---- membership --------------------------------------------------------
    def set_runs(self, run_ids: set[str]) -> None:
        run_ids = set(run_ids)
        if run_ids == self.desired:
            return
        self.desired = run_ids
        self._changed.set()
        if run_ids and (self._task is None or self._task.done()):
            self._closing = False
            self._task = asyncio.create_task(self._main(), name=f"follow:{self.host}")

    def wake(self) -> None:
        """Retry now instead of after the backoff (e.g. the user just logged in)."""
        self._changed.set()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def close(self) -> None:
        self._closing = True
        self.desired = set()
        self._changed.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), 10)
            except (asyncio.TimeoutError, TimeoutError):
                self._task.cancel()
                with contextlib.suppress(BaseException):
                    await self._task
            except Exception:
                pass
        await self._close_stream()

    # ---- status ------------------------------------------------------------
    def _set_status(self, status: str, detail: str | None = None) -> None:
        if status == self.status:
            return
        self.status = status
        data: dict[str, Any] = {"host": self.host, "status": status}
        if detail:
            data["detail"] = detail
        self.engine.emit(None, self.host, "connection.changed", data)

    # ---- main loop ---------------------------------------------------------
    async def _main(self) -> None:
        backoff = self.backoff_min_s
        try:
            while not self._closing and self.desired:
                self._healthy = False
                try:
                    reason = await self._session()
                except ServiceError as e:
                    reason = e.code
                    status = "needs_login" if e.code == "needs_login" else "unreachable"
                    self._set_status(status, e.message)
                except TransportError as e:
                    reason = e.kind
                    self._set_status("reconnecting", e.message)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # pragma: no cover - defensive
                    log.exception("follow channel %s crashed", self.host)
                    reason = f"error: {e}"
                    self._set_status("reconnecting", str(e))
                await self._close_stream()
                self.active = set()
                if self._closing or not self.desired:
                    break
                if reason == "ok":
                    backoff = self.backoff_min_s
                    continue
                if self._healthy:  # the stream worked before it dropped: retry soon, not after a long backoff
                    backoff = self.backoff_min_s
                if self.status not in ("needs_login", "unreachable"):
                    self._set_status("reconnecting", reason)
                self._changed.clear()
                with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), backoff)
                backoff = min(self.backoff_max_s, backoff * 2)
        finally:
            await self._close_stream()
            self.active = set()
            self._set_status("closed")

    async def _close_stream(self) -> None:
        s, self._stream = self._stream, None
        if s is not None:
            with contextlib.suppress(Exception):
                await s.close(timeout_s=3)

    async def _session(self) -> str:
        """One stream lifetime. Returns 'ok' when closed because it became unused, else a reason to reconnect."""
        runs = set(self.desired)
        # CONTRACTS "Sync and follow": sync before (re)opening, so cursors are current and scheduler state is fresh.
        await self.engine.sync(self.host, run_ids=sorted(runs))
        runs = {r for r in self.desired if self.cache.run_row(r) is not None}
        if not runs:
            return "ok"
        stream = await self.remote.follow()
        self._stream = stream
        self.opens += 1
        await stream.send(
            {
                "runs": {r: self.cache.get_cursor(r) for r in sorted(runs)},
                "interval_s": self.interval_s,
                "log_tail_bytes": FOLLOW_LOG_TAIL_BYTES,
            }
        )
        self.active = set(runs)
        queue: asyncio.Queue[dict[str, Any] | None | BaseException] = asyncio.Queue()

        async def reader() -> None:
            try:
                while True:
                    frame = await stream.readline()
                    await queue.put(frame)
                    if frame is None:
                        return
            except BaseException as e:  # noqa: BLE001 - forwarded to the session
                await queue.put(e)

        rtask = asyncio.create_task(reader())
        self.last_frame_at = time.monotonic()
        try:
            while True:
                if self._closing:
                    return "ok"
                remaining = self.dead_after_s - (time.monotonic() - self.last_frame_at)
                if remaining <= 0:
                    return "dead"
                get = asyncio.ensure_future(queue.get())
                chg = asyncio.ensure_future(self._changed.wait())
                done, _ = await asyncio.wait({get, chg}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                if chg not in done:
                    chg.cancel()
                if get not in done:
                    get.cancel()
                    with contextlib.suppress(BaseException):
                        await get
                if chg in done:
                    self._changed.clear()
                    if not await self._apply_membership(stream):
                        return "ok"
                if get in done:
                    item = get.result()
                    batch = [item]
                    while len(batch) < MAX_BATCH:
                        try:
                            batch.append(queue.get_nowait())
                        except asyncio.QueueEmpty:
                            break
                    end = self._apply_batch(batch)
                    if end is not None:
                        return end
        finally:
            rtask.cancel()
            with contextlib.suppress(BaseException):
                await rtask

    async def _apply_membership(self, stream: Stream) -> bool:
        """Send add/remove for the new desired set. False when the channel is no longer needed."""
        want = set(self.desired)
        if not want:
            return False
        add = want - self.active
        remove = self.active - want
        if remove:
            await stream.send({"remove": sorted(remove)})
            self.active -= remove
        if add:
            await self.engine.sync(self.host, run_ids=sorted(add))
            add = {r for r in add if self.cache.run_row(r) is not None}
            if add:
                await stream.send({"add": {r: self.cache.get_cursor(r) for r in sorted(add)}})
                self.active |= add
        return True

    def _apply_batch(self, batch: list[Any]) -> str | None:
        """Apply frames in one transaction. Returns a reason when the stream ended."""
        end: str | None = None
        touched: set[str] = set()
        with self.cache.tx():
            for item in batch:
                if isinstance(item, BaseException):
                    end = f"stream error: {item}"
                    break
                if item is None:
                    end = "eof"
                    break
                self.last_frame_at = time.monotonic()
                self._healthy = True
                typ = item.get("type")
                if typ == "hello":
                    self._set_status("connected")
                elif typ == "ping":
                    self._set_status("connected")
                elif typ == "frame":
                    self._set_status("connected")
                    self.frames += 1
                    as_of = item.get("ts")
                    for run_id, delta in (item.get("runs") or {}).items():
                        if run_id not in self.active or not isinstance(delta, dict):
                            continue
                        self.engine.apply_delta(self.host, run_id, delta, as_of, source="follow")
                        touched.add(run_id)
                elif typ == "error":
                    err = item.get("error") or {}
                    run_id = item.get("run_id") or err.get("run_id")
                    log.warning("follow %s: %s %s", self.host, run_id, err)
                    if run_id and err.get("code") in ("not_found", "forbidden_path"):
                        self.active.discard(run_id)
        for run_id in touched:
            self.engine.refresh_snapshot(run_id)
        return end
