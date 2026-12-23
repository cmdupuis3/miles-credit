"""The sync engine: one batched ``sync`` call per site, applying deltas to the cache and emitting local events.

Policy (remote-protocol.md "sync"; CONTRACTS "Sync and follow"):

- ``progress: "latest"`` for runs seen for the first time and runs not refreshed for over an hour (charts come
  from ``history``); ``"all"`` otherwise. A request mixing both kinds is split in two calls.
- ``RunDelta.more`` is honoured by looping on those runs with their new cursors.
- The ledger is synced once per *site* (profiles sharing ``hello.credit_home`` + ``hello.user``); a sync through
  any profile of a site covers the site's runs.
- Applying a delta (events, CSV rows, log text, run.json and the merged cursor) is one cache transaction, and
  event storage dedupes on ``(run_id, file, off)``, so retries and overlap with follow are harmless.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from ..models import RunSnapshot, SyncReport
from ..service_api import ServiceError
from .bus import Notifier
from .cache import Cache
from .health import FINAL_STATES, derive, gather
from .remote import RemoteClient
from .timeutil import Clock, iso, parse_ts, utcnow

log = logging.getLogger(__name__)

GAP_LATEST_S = 3600.0
LOG_TAIL_BYTES = 65536
MAX_MORE_LOOPS = 50
HELLO_TTL_S = 24 * 3600
TERMINAL_TYPES = {"job.exited", "job.signaled", "train.stopped", "error", "run.cancelled", "job.started"}


class Sites:
    """Groups host profiles that share one GLADE home (CONTRACTS "Sync and follow"), from cached ``hello`` results."""

    def __init__(self, cache: Cache, hosts: list[str]):
        self.cache = cache
        self.hosts = list(hosts)

    def hello(self, host: str) -> dict[str, Any] | None:
        return self.cache.kv_get(f"hello:{host}")

    def site_of(self, host: str) -> str:
        h = self.hello(host)
        if h and h.get("credit_home") and h.get("user"):
            return f"{h['user']}@{os.path.normpath(str(h['credit_home']))}"
        return f"host:{host}"

    def members(self, host: str) -> list[str]:
        key = self.site_of(host)
        return [h for h in self.hosts if self.site_of(h) == key] or [host]

    def groups(self, hosts: list[str] | None = None) -> list[list[str]]:
        out: dict[str, list[str]] = {}
        for h in hosts or self.hosts:
            out.setdefault(self.site_of(h), []).append(h)
        return list(out.values())


class SyncEngine:
    def __init__(
        self,
        cache: Cache,
        notifier: Notifier,
        remote_for: Callable[[str], RemoteClient],
        sites: Sites,
        clock: Clock = utcnow,
    ):
        self.cache = cache
        self.notifier = notifier
        self.remote_for = remote_for
        self.sites = sites
        self.clock = clock
        self._locks: dict[str, asyncio.Lock] = {}
        # Hooks set by the Service.
        self.on_snapshot: Callable[[RunSnapshot, RunSnapshot | None], None] | None = None
        self.on_terminal_event: Callable[[str, str], None] | None = None
        self.on_csv_pending: Callable[[str], None] | None = None
        self.on_csv_cleared: Callable[[str], None] | None = None
        self.csv_pending: set[str] = set()
        self.host_failing: Callable[[str], bool] = lambda host: False

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    # ---- hello / sites ----------------------------------------------------
    async def ensure_hello(self, host: str, force: bool = False) -> dict[str, Any]:
        cached, at = self.cache.kv_get_with_time(f"hello:{host}")
        if cached and not force and at and time.time() - at < HELLO_TTL_S:
            return cached
        res = await self.remote_for(host).hello()
        self.cache.kv_set(f"hello:{host}", res)
        return res

    # ---- the sync call ----------------------------------------------------
    def _needs_latest(self, run_id: str, cursor: Any) -> bool:
        if cursor is None:
            return True
        row = self.cache.run_row(run_id)
        synced = row.get("synced_at") if row else None
        return synced is None or (time.time() - synced) > GAP_LATEST_S

    def candidate_runs(self, hosts: list[str]) -> list[str]:
        out = []
        for host in hosts:
            for row in self.cache.run_rows(host=host):
                if row.get("missing") or row.get("finalized"):
                    continue
                out.append(row["run_id"])
        return out

    async def sync(
        self, host: str, run_ids: list[str] | None = None, scheduler: bool = True, ledger: bool | None = None
    ) -> SyncReport:
        """Sync one host's site. ``run_ids`` narrows the run set.

        The ledger is read when ``ledger`` is true; by default always, except for a targeted sync of runs that are
        all already known (``get_run``, follow (re)opens, csv_pending resyncs), which saves a round trip.
        """
        try:
            await self.ensure_hello(host)
        except ServiceError as e:
            self.cache.set_host_error(host, e.code, e.message)
            raise
        if ledger is None:
            ledger = run_ids is None or any(self.cache.run_row(r) is None for r in run_ids) or not run_ids
        members = self.sites.members(host)
        site = self.sites.site_of(host)
        async with self._lock(site):
            return await self._sync_locked(host, site, members, run_ids, scheduler, ledger)

    async def _sync_locked(
        self, host: str, site: str, members: list[str], run_ids: list[str] | None, scheduler: bool, ledger: bool
    ) -> SyncReport:
        remote = self.remote_for(host)
        if run_ids is None:
            runs = self.candidate_runs(members)
        else:
            runs = [r for r in run_ids if self.cache.run_row(r) is not None]
        known_before = set(self.cache.run_ids(include_removed=True))
        cursors = {r: self.cache.get_cursor(r) for r in runs}
        ledger_offset = int(self.cache.host_state(f"site:{site}")["ledger_offset"] or 0)
        latest = {r: c for r, c in cursors.items() if self._needs_latest(r, c)}
        allg = {r: c for r, c in cursors.items() if r not in latest}

        report = SyncReport(host=host, as_of=None, runs_updated=0, new_runs=0, events=0)
        # CONTRACTS "Sync and follow": the call that reads the ledger always uses progress "latest" (first sight of new
        # runs); runs synced recently go in a separate "all" call.
        calls: list[tuple[str, dict[str, Any], bool]] = []
        if ledger or latest:
            calls.append(("latest", latest, ledger))
        if allg:
            calls.append(("all", allg, False))
        touched: set[str] = set()
        new_runs: list[str] = []
        as_of: str | None = None
        ledger_reset = False

        def apply_resp(resp: dict[str, Any], req_runs: dict[str, Any], with_ledger: bool) -> dict[str, Any]:
            nonlocal ledger_offset, ledger_reset, as_of
            as_of = resp.get("as_of") or as_of
            if with_ledger or resp.get("ledger"):
                if resp.get("ledger_reset"):
                    ledger_reset = True
                added = self._apply_ledger(host, resp)
                new_runs.extend(added)
                ledger_offset = int(resp.get("ledger_offset") if resp.get("ledger_offset") is not None
                                    else ledger_offset)  # fmt: skip
                self.cache.set_host_ok(f"site:{site}", ledger_offset, None, ledger_reset=bool(resp.get("ledger_reset")))
                for rid in added:  # emitted now, so a later failing call can't lose them
                    self.emit(rid, host, "run.added", {}, ts=resp.get("as_of"))
            more: dict[str, Any] = {}
            for run_id, delta in (resp.get("runs") or {}).items():
                delta = delta or {}
                # A run we already knew that comes back with a null cursor (ledger reset, or the ledger line was
                # re-read) must not have its log/CSV history re-appended.
                skip = run_id not in req_runs and run_id in known_before
                report.events += self.apply_delta(host, run_id, delta, resp.get("as_of"), source="sync",
                                                  req_cursor=req_runs.get(run_id), skip_parts=skip)  # fmt: skip
                touched.add(run_id)
                if delta.get("more"):
                    more[run_id] = delta.get("cursor")
                if delta.get("csv_pending"):  # absent means false (older credit.remote)
                    self.csv_pending.add(run_id)
                else:
                    self.csv_pending.discard(run_id)
                    if self.on_csv_cleared:
                        self.on_csv_cleared(run_id)
            self._apply_scheduler(resp, report)
            return more

        try:
            for mode, req_runs, with_ledger in calls:
                resp = await remote.call(
                    "sync",
                    {
                        "ledger_offset": ledger_offset,
                        "runs": req_runs,
                        "progress": mode,
                        "log_tail_bytes": LOG_TAIL_BYTES,
                        "scheduler": scheduler,
                    },
                )
                more = apply_resp(resp, req_runs, with_ledger)
                loops = 0
                while more and loops < MAX_MORE_LOOPS:  # RunDelta.more: page on with the new cursors
                    loops += 1
                    resp2 = await remote.call(
                        "sync",
                        {"ledger_offset": ledger_offset, "runs": more, "progress": mode,
                         "log_tail_bytes": LOG_TAIL_BYTES, "scheduler": False},
                    )  # fmt: skip
                    more = apply_resp(resp2, more, False)
        except ServiceError as e:
            self.cache.set_host_error(host, e.code, e.message)
            for run_id in touched | set(new_runs):
                self.refresh_snapshot(run_id)
            raise
        for run_id in touched:
            self.cache.touch_run(run_id, as_of)
        self.cache.set_host_ok(f"site:{site}", None, as_of)
        for m in members:
            self.cache.set_host_ok(m, None, as_of)
        report.as_of = parse_ts(as_of)
        report.new_runs = len(new_runs)
        parents = set()
        for run_id in new_runs:  # a resumed child changes its parent's state (remote-protocol.md "Run state")
            led = (self.cache.run_row(run_id) or {}).get("ledger") or {}
            if led.get("parent_run_id") and self.cache.run_row(led["parent_run_id"]) is not None:
                parents.add(str(led["parent_run_id"]))
        for run_id in touched | set(new_runs) | parents:
            if self.refresh_snapshot(run_id):
                report.runs_updated += 1
            self._maybe_finalize(run_id)
        for run_id in sorted(self.csv_pending & touched):
            if self.on_csv_pending:
                self.on_csv_pending(run_id)
        self.emit(None, host, "sync.completed", {"host": host, "as_of": as_of, "runs": sorted(touched)}, ts=as_of)
        return report

    def _maybe_finalize(self, run_id: str) -> None:
        """CONTRACTS "Sync and follow": all jobs terminal and no CSV pending after a sync → ignore later CSV/log parts
        for this run."""
        if run_id in self.csv_pending:
            return
        row = self.cache.run_row(run_id)
        if row is None or row.get("finalized"):
            return
        snap = row.get("snapshot") or {}
        if snap.get("state") not in FINAL_STATES or not snap.get("jobs"):
            return
        for j in snap.get("jobs") or []:
            if j.get("state") in ("queued", "held", "running") and not j.get("ended_at"):
                return
        self.cache.set_finalized(run_id)

    def _apply_ledger(self, host: str, resp: dict[str, Any]) -> list[str]:
        new = []
        for entry in resp.get("ledger") or []:
            if not isinstance(entry, dict):
                continue
            if self.cache.upsert_ledger_entry(host, entry) == "new":
                new.append(entry["run_id"])
        return new

    def _apply_scheduler(self, resp: dict[str, Any], report: SyncReport) -> None:
        sched = resp.get("scheduler") or {}
        for server, msg in (resp.get("scheduler_errors") or {}).items():
            report.errors.append(f"scheduler {server}: {msg}")
        if not sched:
            return
        job_map = self._job_map()
        as_of = resp.get("as_of")
        for job_id, js in sched.items():
            run_id = job_map.get(job_id)
            if run_id is None or not isinstance(js, dict):
                continue
            self.cache.set_job_state(run_id, job_id, js, as_of)

    def _job_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for row in self.cache.run_rows(include_removed=True):
            for j in (row.get("run_json") or {}).get("jobs") or []:
                if j.get("job_id"):
                    out[str(j["job_id"])] = row["run_id"]
        for ev in self.cache.events_after(0, types=["job.submitted"], limit=1_000_000):
            jid = (ev.get("data") or {}).get("job_id")
            if jid and ev.get("run_id"):
                out.setdefault(str(jid), ev["run_id"])
        return out

    # ---- applying deltas ----------------------------------------------------
    def apply_delta(
        self,
        host: str,
        run_id: str,
        delta: dict[str, Any],
        as_of: str | None,
        source: str,
        req_cursor: Any = None,
        skip_parts: bool = False,
    ) -> int:
        """Apply one RunDelta in a single transaction. Returns the number of new remote events.

        Overlapping deliveries (sync and follow both carrying the same bytes) are made harmless: events dedupe on
        ``(run_id, file, off)``, log parts at or below the stored offset are dropped, and ``csv.rows`` is emitted only
        for rows not stored yet. Stale resets (older than what is stored) are ignored (CONTRACTS "Sync and follow"),
        and finalized runs ignore CSV and log parts entirely.
        """
        ts = as_of or iso(self.clock())
        n_new = 0
        terminal: set[str] = set()
        new_cur = delta.get("cursor") if isinstance(delta.get("cursor"), dict) else {}
        with self.cache.tx():
            self.cache.ensure_run(host, run_id)
            row = self.cache.run_row(run_id) or {}
            skip_parts = skip_parts or bool(row.get("finalized"))
            stored_cur = self.cache.get_cursor(run_id) or {}
            if delta.get("run"):
                self.cache.set_run_json(run_id, delta["run"])
                for j in delta["run"].get("jobs") or []:
                    if j.get("job_id"):
                        self.cache.set_job_meta(run_id, str(j["job_id"]), j.get("job_key"), j.get("index"))
            if "missing" in delta:
                self.cache.set_missing(run_id, bool(delta.get("missing")))
            evs = sorted((e for e in delta.get("events") or [] if isinstance(e, dict)),
                         key=lambda e: (str(e.get("ts") or ""), str(e.get("file") or ""), e.get("off") or 0))  # fmt: skip
            for ev in evs:
                if self.cache.insert_event(run_id, host, ev) is not None:
                    n_new += 1
                    if ev.get("type") in TERMINAL_TYPES:
                        terminal.add(str(ev.get("type")))

            # ---- CSV
            csv = delta.get("csv")
            csv_reset_ok = False
            if isinstance(csv, dict) and not skip_parts:
                reset = bool(csv.get("reset"))
                st_mtime = _num((stored_cur.get("csv") or {}).get("mtime"))
                new_mtime = _num((new_cur.get("csv") or {}).get("mtime"))
                stale_reset = reset and st_mtime is not None and new_mtime is not None and new_mtime < st_mtime
                if not stale_reset:
                    stored_n = 0 if reset else self.cache.csv_count(run_id)
                    self.cache.apply_csv(run_id, csv)
                    first = int(csv.get("first_row") or 0)
                    rows = list(csv.get("rows") or [])
                    skip_n = max(0, stored_n - first)
                    if reset or rows[skip_n:]:
                        self._emit_tx(run_id, host, "csv.rows",
                                      {"columns": csv.get("columns") or [], "rows": rows[skip_n:],
                                       "first_row": first + skip_n, "reset": reset}, ts)  # fmt: skip
                    csv_reset_ok = reset

            # ---- logs
            reset_logs: list[str] = []
            tails = self.cache.log_tails(run_id) if delta.get("logs") else {}
            for jk, lg in (delta.get("logs") or {}).items():
                if not isinstance(lg, dict) or skip_parts:
                    continue
                stored = tails.get(jk)
                path = lg.get("path")
                off = lg.get("offset", lg.get("off"))
                same_path = stored is not None and stored.get("path") == path
                if lg.get("reset"):
                    if not self._accept_log_reset(jk, stored, stored_cur, new_cur, req_cursor):
                        continue
                    reset_logs.append(jk)
                elif same_path and off is not None and stored.get("offset") is not None and off <= stored["offset"]:
                    continue  # already applied (sync and follow overlap)
                replace = bool(lg.get("reset") or lg.get("truncated") or (stored is not None and not same_path))
                text = lg.get("text") or ""
                frame = lg.get("current_frame")
                self.cache.append_log(run_id, jk, path, text, frame, off, ts, truncated=replace)
                if text:
                    # `start`/`offset`: the byte range of the log file this text came from (`start` is null when it
                    # doesn't follow the previous append: a reset, a cut, or another file), so readers that fetched
                    # the log can drop appends they already have.
                    start = stored.get("offset") if same_path and not replace and stored is not None else None
                    self._emit_tx(run_id, host, "log.appended",
                                  {"job_key": jk, "text": text, "path": path, "start": start, "offset": off},
                                  ts)  # fmt: skip
                if frame and frame != (stored or {}).get("current_frame"):
                    self._emit_tx(run_id, host, "log.frame", {"job_key": jk, "frame": frame}, ts)

            if delta.get("cursor") is not None:
                self.cache.set_cursor(run_id, delta["cursor"], reset_csv=csv_reset_ok, reset_logs=reset_logs)
            if source == "follow" and as_of:
                self.cache.touch_run(run_id, as_of)
        self.notifier.notify()
        if terminal and source == "follow" and self.on_terminal_event:
            for t in terminal:
                self.on_terminal_event(run_id, t)
        return n_new

    @staticmethod
    def _accept_log_reset(
        jk: str, stored: dict[str, Any] | None, stored_cur: dict[str, Any], new_cur: dict[str, Any], req_cursor: Any
    ) -> bool:
        """Accept a log reset unless it is older than what is stored (CONTRACTS "Sync and follow")."""
        if stored is None:
            return True
        st = (stored_cur.get("logs") or {}).get(jk) or {}
        nw = (new_cur.get("logs") or {}).get(jk) or {}
        if not st or st.get("path") != nw.get("path"):
            return True  # new log identity (remote-protocol.md "Log text")
        if isinstance(req_cursor, dict) and ((req_cursor.get("logs") or {}).get(jk) or {}) == st:
            return True  # nobody advanced this log since the request was sent: the reset is current
        st_size, nw_size = _num(st.get("size")), _num(nw.get("size"))
        return st_size is None or nw_size is None or nw_size >= st_size

    # ---- local events ----------------------------------------------------
    def _emit_tx(self, run_id: str | None, host: str | None, typ: str, data: dict[str, Any], ts: str | None) -> int | None:
        return self.cache.insert_event(run_id, host, {"type": typ, "ts": ts or iso(self.clock()), "data": data},
                                       dedupe=False)  # fmt: skip

    def emit(self, run_id: str | None, host: str | None, typ: str, data: dict[str, Any], ts: str | None = None) -> int | None:
        seq = self._emit_tx(run_id, host, typ, data, ts)
        self.notifier.notify()
        return seq

    # ---- snapshots -------------------------------------------------------
    def snapshot(self, run_id: str, now: datetime | None = None) -> RunSnapshot | None:
        facts = gather(self.cache, run_id)
        if facts is None:
            return None
        facts.stale = self.host_failing(facts.host)
        return derive(facts, now or self.clock())

    def refresh_snapshot(self, run_id: str) -> bool:
        """Recompute and store a run's snapshot; emit ``run.updated`` when something visible changed."""
        row = self.cache.run_row(run_id)
        if row is None:
            return False
        old = row.get("snapshot")
        snap = self.snapshot(run_id)
        if snap is None:
            return False
        new = snap.model_dump(mode="json")
        new["stale"] = False
        self.cache.set_snapshot(run_id, new)
        keys = ("state", "health", "progress", "latest_epoch", "detail", "rollout")
        changed = old is None or any(old.get(k) != new.get(k) for k in keys)
        if changed:
            self.emit(run_id, row["host"], "run.updated",
                      {"state": new["state"], "health": new["health"], "as_of": new.get("as_of"),
                       "detail": new.get("detail")}, ts=new.get("as_of"))  # fmt: skip
            if self.on_snapshot:
                with contextlib.suppress(Exception):
                    old_snap = RunSnapshot.model_validate(old) if old else None
                    self.on_snapshot(snap, old_snap)
        return changed


AsyncHook = Callable[..., Awaitable[None]]


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return None
