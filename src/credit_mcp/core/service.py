"""``Service``: the one service every face (MCP, HTTP, CLI) codes against, and tests drive over ``core.fake``.

Construction::

    svc = Service()                                   # $CREDIT_MCP_HOME/config.yaml hosts, real transports
    svc = Service(home=tmp, transports={"fake": FakeTransport("fake", hpc)}, auto_sync=False)
    await svc.start(); ...; await svc.stop()

Rules:

- Use one ``Service`` from one asyncio event loop (the loop that called ``start``). Methods are coroutines except
  ``hosts``, ``default_host`` and ``subscribe`` (an async generator).
- Several processes may share ``$CREDIT_MCP_HOME``. The one holding ``flock`` on ``owner.lock`` is the *owner* and
  runs follow channels and background syncs; others only sync on demand and see the owner's events by polling the
  cache (CONTRACTS A1.12). ``svc.is_owner`` says which.
- Reads honour ``max_age_s`` and never fail because a host is offline: they return cached data with ``stale=True``.
  Actions that must reach HPC (plan, start, cancel, write) raise ``ServiceError`` (``credit_mcp.service_api``) with
  code ``needs_login`` or ``unreachable`` instead.
- ``inproc`` hosts (CONTRACTS A7): the studio holds the SSH session in memory (``begin_login``/``continue_login``).
  Any other process sends its verbs to the studio (``StudioDelegateTransport``) and never opens SSH itself. A
  non-studio owner hands ownership to a studio that starts later, so the studio runs the follow channels.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import logging
import os
import hashlib
import re
import secrets
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from ..models import (
    GUIDE_FIXED_TARGETS,
    GUIDE_MAX_STEPS,
    ActivityEntry,
    ActivityPage,
    CancelResult,
    CheckResult,
    ConfigText,
    ConnectionStatus,
    Diagnosis,
    EditOp,
    EditResult,
    EventPage,
    Experiment,
    FileEntry,
    Finding,
    GuideState,
    GuideStep,
    GuideStepIn,
    HostInfo,
    Listing,
    LocalEvent,
    Logs,
    Metrics,
    OutputFile,
    Outputs,
    Plan,
    PlanBudget,
    RunKind,
    RunSnapshot,
    StudioContext,
    StudioFocus,
    SyncReport,
    WaitResult,
)
from ..service_api import APPROVAL_ACTIONS, ProgressCallback, ServiceError, WaitUntil
from .bus import POLL_S, Notifier
from .cache import Cache
from .configedit import apply_ops, unified_diff
from .diagnose import diagnose
from .experiments import group_experiments
from .follow import FollowChannel
from .health import FINAL_STATES, cancel_cli, settle_job_views
from .planner import Planner
from .delegate import StudioDelegateTransport, read_studio_info
from .delegate import _default_client as _default_studio_client
from .inproc import InprocSSHTransport, InprocTransport
from .remote import RemoteClient, transport_error_to_service
from .settings import HostProfile, Settings, load_settings
from .sync import Sites, SyncEngine
from .timeutil import Clock, iso, parse_ts, utcnow
from .transport import Transport, TransportError, make_transport

# A stored snapshot missing one of these predates a field and is derived again (list_runs).
SNAPSHOT_FIELDS = frozenset(RunSnapshot.model_fields)

log = logging.getLogger(__name__)

OFFLINE_CODES = {"needs_login", "unreachable", "internal"}
LOCK_RETRY_S = 10.0
STUDIO_LOCK_RETRY_S = 1.0
STUDIO_WATCH_S = 2.0
REMOTE_VERB = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_REMOTE_TIMEOUT_S = 4 * 3600.0
WAIT_SYNC_EVERY_S = 60.0
DEFAULT_HISTORY_FIELDS = ["loss.mean", "loss_epoch", "lr", "grad_norm"]
ALL = "*"
APPROVAL_TTL_S = 3600.0
GUI_OPEN_S = 75.0  # a visible focus report this recent means the studio is open in a browser
SHOW_TABS = ("monitor", "config", "launch", "results", "files")
SEEN_KEY = "activity.seen"
GUIDE_TARGET = re.compile(r"^(experiment|tab:(monitor|config|launch|results|files)|field:[A-Za-z0-9_.\\\[\]-]{1,200}"
                          r"|approval:appr-[0-9a-f]{6,32}|button:connect:[A-Za-z0-9_.-]{1,64})$")  # fmt: skip
PROGRESS_EVERY_S = 5.0
# What each approvable action may be asked with. Never `confirm_gpu_hours`: only the person types that, in the studio.
APPROVAL_ARGS = {
    "start_run": ("plan_id", "created_by"),
    "cancel_run": ("run_id", "scope"),
    "adopt_run": ("save_loc", "config", "kind", "name", "job_ids", "scheduler", "host"),
    "edit_config": ("path", "ops", "write", "if_sha256", "check", "host"),
    "create_config": ("path", "state", "write", "host"),
    "copy_template": ("name", "dest", "check", "host"),
    "convert_config": ("path", "output", "answers", "host"),
}


class Service:
    def __init__(
        self,
        home: str | os.PathLike | None = None,
        settings: Settings | None = None,
        transports: dict[str, Transport] | None = None,
        clock: Clock | None = None,
        auto_sync: bool = True,
        owner: bool | None = None,
        studio: bool = False,
        ssh_connector: Any = None,
        studio_client_factory: Any = None,
    ):
        """``studio``: this process is CREDIT Studio (``create_app`` also sets it via ``set_studio``).
        ``ssh_connector`` / ``studio_client_factory``: test seams for ``inproc`` hosts (the TCP connect, and the
        HTTP client used to reach the studio)."""
        self.settings = settings or load_settings(home)
        self.home = Path(self.settings.home)
        self.clock: Clock = clock or utcnow
        self.auto_sync = auto_sync
        self._force_owner = owner
        self.studio = studio
        self.studio_url: str | None = None
        self._studio_client_factory = studio_client_factory
        self._approvals: dict[str, dict[str, Any]] = {}  # S4: only ever filled in the studio process
        self._focus: dict[str, Any] | None = None  # the studio's browser tab, now (Amendment 10)
        self._focus_at = 0.0
        self._guide = GuideState()  # Claude's guide in the GUI (Amendment 11)
        self.transports: dict[str, Transport] = {}
        for name, prof in self.settings.hosts.items():
            if prof.transport == "inproc":
                self.transports[name] = self.make_inproc(prof, ssh_connector, studio_client_factory)
            else:
                self.transports[name] = make_transport(prof)
        for name, t in (transports or {}).items():
            self.transports[name] = t
            if name not in self.settings.hosts:
                self.settings.hosts[name] = t.profile
        self.remotes = {n: RemoteClient(t) for n, t in self.transports.items()}
        self.cache: Cache | None = None
        self.engine: SyncEngine | None = None
        self.planner: Planner | None = None
        self.notifier = Notifier()
        self.channels: dict[str, FollowChannel] = {}
        self.is_owner = False
        self._lock_fd: int | None = None
        self._owner_tasks: set[asyncio.Task] = set()
        self._tasks: set[asyncio.Task] = set()
        self._consumers: dict[str, int] = {}
        self._conn_state: dict[str, str] = {}
        self._pending_syncs: dict[str, asyncio.Task] = {}
        self._started = False
        self.follow_interval_s = float(self.settings.option("follow_interval_s"))
        self.sync_queued_every_s = float(self.settings.option("sync_queued_every_s"))
        self.wait_sync_every_s = WAIT_SYNC_EVERY_S
        self.follow_kwargs: dict[str, Any] = {}
        self.csv_pending_resync_s = CSV_PENDING_RESYNC_S
        self._csv_pending_since: dict[str, float] = {}

    # =====================================================================
    # lifecycle
    # =====================================================================
    async def start(self) -> None:
        """Open the cache and start background work (follow channels, queued-run syncs)."""
        if self._started:
            return
        self.home.mkdir(parents=True, exist_ok=True)
        self.cache = Cache(self.settings.cache_path)
        self.planner = Planner(self.cache, float(self.settings.option("plan_ttl_s")))
        self.engine = SyncEngine(self.cache, self.notifier, self._remote, Sites(self.cache, list(self.transports)),
                                 clock=self.clock)  # fmt: skip
        self.engine.host_failing = self._host_failing
        self.engine.on_snapshot = lambda new, old: self._update_follow()
        self.engine.on_terminal_event = self._on_terminal_event
        self.engine.on_csv_pending = self._on_csv_pending
        self.engine.on_csv_cleared = lambda rid: self._csv_pending_since.pop(rid, None)
        self._started = True
        if self._force_owner is not None:
            self.is_owner = self._force_owner
        else:
            self.is_owner = self._try_lock()
        if self.is_owner:
            self._become_owner()
        else:
            self._spawn(self._lock_retry_loop())

    async def stop(self) -> None:
        """Stop background work and close follow channels and the cache."""
        if not self._started:
            return
        self._started = False
        for t in list(self._tasks) + list(self._pending_syncs.values()):
            t.cancel()
        for t in list(self._tasks) + list(self._pending_syncs.values()):
            with contextlib.suppress(BaseException):
                await t
        self._tasks.clear()
        self._pending_syncs.clear()
        for ch in self.channels.values():
            with contextlib.suppress(Exception):
                await ch.close()
        self.channels.clear()
        for t in self.transports.values():
            if isinstance(t, InprocTransport):  # the session lives exactly as long as this service
                with contextlib.suppress(Exception):
                    await t.session.logout()
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            self._lock_fd = None
        self.is_owner = False
        if self.cache is not None:
            self.cache.close()

    async def __aenter__(self) -> "Service":
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    def _spawn(self, coro: Any) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def _try_lock(self) -> bool:
        path = self.home / "owner.lock"
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False  # read-only home (e.g. a sandbox): run as a non-owner
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        self._lock_fd = fd
        return True

    async def _lock_retry_loop(self) -> None:
        while not self.is_owner and self._started:
            await asyncio.sleep(STUDIO_LOCK_RETRY_S if self.studio else LOCK_RETRY_S)
            if self._studio_elsewhere():
                continue  # leave ownership to the running studio (it holds the inproc sessions)
            if self._try_lock():
                self.is_owner = True
                self._become_owner()

    def _become_owner(self) -> None:
        self._owner_tasks.add(self._spawn(self._background_loop()))
        if self._force_owner is None and not self.studio and self._inproc_hosts():
            self._owner_tasks.add(self._spawn(self._studio_watch()))
        self._update_follow()

    # ---- inproc hosts and the studio (A7) ----------------------------------
    def make_inproc(self, prof: HostProfile, connector: Any = None, client_factory: Any = None) -> InprocTransport:
        session = InprocSSHTransport(prof, self.home, connector=connector)
        delegate = StudioDelegateTransport(prof, self.home, client_factory=client_factory)
        return InprocTransport(session, delegate, is_studio=lambda: self.studio)

    def set_studio(self, url: str | None = None) -> None:
        """Mark this process as CREDIT Studio (called by the studio app before ``start``)."""
        self.studio = True
        self.studio_url = url

    def _inproc_hosts(self) -> list[str]:
        return [h for h, t in self.transports.items() if isinstance(t, InprocTransport)]

    def _inproc(self, host: str) -> InprocTransport:
        h = self._host(host)
        t = self.transports[h]
        if not isinstance(t, InprocTransport):
            raise ServiceError("unsupported", f"{h} uses the {t.kind} transport; only inproc hosts log in from "
                               "CREDIT Studio.", data={"host": h})  # fmt: skip
        return t

    def _studio_elsewhere(self) -> bool:
        """A live CREDIT Studio other than this process (only meaningful when there are inproc hosts)."""
        return not self.studio and bool(self._inproc_hosts()) and read_studio_info(self.home) is not None

    async def _studio_watch(self) -> None:
        """A non-studio owner hands ownership to a studio that starts later (A1.12 + A7.3)."""
        while self.is_owner:
            await asyncio.sleep(STUDIO_WATCH_S)
            if not self._studio_elsewhere():
                continue
            if any(t.session.connected for t in self.transports.values() if isinstance(t, InprocTransport)):
                continue
            await self._release_owner()
            return

    async def _release_owner(self) -> None:
        log.info("handing ownership to CREDIT Studio")
        self.is_owner = False
        current = asyncio.current_task()
        for t in list(self._owner_tasks):
            if t is not current:
                t.cancel()
        self._owner_tasks.clear()
        for ch in list(self.channels.values()):
            with contextlib.suppress(Exception):
                await ch.close()
        self.channels.clear()
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            self._lock_fd = None
        self._spawn(self._lock_retry_loop())

    def _login_allowed(self) -> None:
        if not (self.is_owner or self.studio):
            raise ServiceError("unsupported", "log in from CREDIT Studio")

    async def begin_login(self, host: str) -> dict[str, Any]:
        """Start logging in to an `inproc` host: {login_id, state, prompts, instructions, host_key} (A7.2)."""
        t = self._inproc(host)
        self._login_allowed()
        res = await t.session.begin_login()
        self._after_login(t.host, res)
        return res

    async def continue_login(
        self, host: str, login_id: str, responses: list[str] | None = None, trust_host_key: bool = False
    ) -> dict[str, Any]:
        """Answer the prompts of a login, or confirm a first-seen host key (A7.2)."""
        t = self._inproc(host)
        self._login_allowed()
        res = await t.session.continue_login(login_id, responses=responses, trust_host_key=trust_host_key)
        self._after_login(t.host, res)
        return res

    def _after_login(self, host: str, res: dict[str, Any]) -> None:
        if res.get("state") != "connected" or not self._started:
            return
        self._note_conn(host, "connected")
        ch = self.channels.get(host)
        if ch is not None:
            ch.wake()
        self._update_follow()

    async def logout(self, host: str) -> None:
        """Close the in-process SSH session of `host`."""
        t = self._inproc(host)
        self._login_allowed()
        await t.session.logout()
        if self._started:
            self._note_conn(host, "needs_login", t.session.login_hint())

    async def remote_call(
        self, host: str, verb: str, request: dict[str, Any] | None = None, timeout_s: float | None = None
    ) -> dict[str, Any]:
        """One verb over this process's own transport (the studio side of A7.3); never delegates again. Returns the
        remote response object."""
        h = self._host(host)
        if not isinstance(verb, str) or not REMOTE_VERB.match(verb):
            raise ServiceError("bad_request", "verb must be a credit.remote verb name")
        if verb == "follow":
            raise ServiceError("unsupported", "follow is not delegated; only the owner follows (A1.12)")
        if request is not None and not isinstance(request, dict):
            raise ServiceError("bad_request", "request must be an object")
        from .remote import HEAVY_TIMEOUT_S, HEAVY_VERBS, LIGHT_TIMEOUT_S

        if timeout_s is None:
            timeout_s = HEAVY_TIMEOUT_S if verb in HEAVY_VERBS else LIGHT_TIMEOUT_S
        timeout_s = min(max(float(timeout_s), 1.0), MAX_REMOTE_TIMEOUT_S)
        t = self.transports[h]
        target = t.session if isinstance(t, InprocTransport) else t
        try:
            return await target.call(verb, request or {}, timeout_s=timeout_s)
        except TransportError as e:
            raise transport_error_to_service(e, target) from e

    async def _background_loop(self) -> None:
        if self.auto_sync:
            for group in self.engine_().sites.groups():
                for host in group:
                    with contextlib.suppress(ServiceError):
                        await self.engine_().sync(host)
                        break
        last: dict[str, float] = {h: time.monotonic() for h in self.transports}
        while True:
            await asyncio.sleep(min(30.0, max(1.0, self.sync_queued_every_s / 4)))
            if not self.auto_sync:
                continue
            for host in self.transports:
                if time.monotonic() - last.get(host, 0) < self.sync_queued_every_s:
                    continue
                last[host] = time.monotonic()
                followed = self.channels.get(host).active if host in self.channels else set()
                ids = [r["run_id"] for r in self.cache_().run_rows(host=host)
                       if r.get("state") in ("queued", "running", "unknown", None) and r["run_id"] not in followed]  # fmt: skip
                if ids:
                    with contextlib.suppress(ServiceError):
                        await self.engine_().sync(host, run_ids=ids)

    # ---- small accessors -------------------------------------------------
    def cache_(self) -> Cache:
        if self.cache is None or not self._started:
            raise ServiceError("internal", "Service not started: await service.start() first")
        return self.cache

    def engine_(self) -> SyncEngine:
        self.cache_()
        assert self.engine is not None
        return self.engine

    def planner_(self) -> Planner:
        self.cache_()
        assert self.planner is not None
        return self.planner

    def _remote(self, host: str) -> RemoteClient:
        if host not in self.remotes:
            raise ServiceError("unknown_host", f"Unknown host {host!r}. Configured: {', '.join(self.remotes) or 'none'}")
        return self.remotes[host]

    def _host(self, host: str | None) -> str:
        if host is None:
            return self.default_host()
        if host not in self.transports:
            raise ServiceError("unknown_host", f"Unknown host {host!r}. Configured: {', '.join(self.transports) or 'none'}")
        return host

    def _run_row(self, run_id: str) -> dict[str, Any]:
        row = self.cache_().run_row(run_id)
        if row is None or row.get("removed"):
            raise ServiceError("unknown_run", f"Unknown run {run_id!r}. Try sync() or list_runs().")
        return row

    def _run_host(self, run_id: str) -> str:
        host = self._run_row(run_id)["host"]
        if host in self.transports:
            return host
        for h in self.transports:  # A1.13: any profile of the same site may serve the run
            if self.engine_().sites.site_of(h) == self.engine_().sites.site_of(host):
                return h
        raise ServiceError("unknown_host", f"Run {run_id} belongs to host {host!r}, which is not configured.")

    def _host_failing(self, host: str) -> bool:
        st = self.cache_().host_state(host)
        err_at, ok_at = st.get("last_error_at"), st.get("last_ok")
        return bool(err_at and (ok_at is None or err_at > ok_at))

    def _note_conn(self, host: str, state: str, detail: str | None = None) -> None:
        if self._conn_state.get(host) != state:
            self._conn_state[host] = state
            data: dict[str, Any] = {"host": host, "status": state}
            if detail:
                data["detail"] = detail
            self.engine_().emit(None, host, "connection.changed", data)

    def _degrade(self, host: str, e: ServiceError) -> bool:
        """A4.3: True when a read may fall back to cached data (offline, or a crashed/internal verb)."""
        if e.code not in OFFLINE_CODES:
            return False
        if e.code != "internal":
            self._offline(host, e)
        return True

    def _offline(self, host: str, e: ServiceError) -> None:
        self.cache_().set_host_error(host, e.code, e.message)
        if e.code in ("needs_login", "unreachable"):
            self._note_conn(host, e.code)

    # =====================================================================
    # hosts and session
    # =====================================================================
    def hosts(self) -> list[HostInfo]:
        d = self.default_host_or_none()
        return [
            HostInfo(name=n, transport=p.transport, ssh=p.ssh,  # type: ignore[arg-type]
                     python=p.python, default=n == d)
            for n, p in self.settings.hosts.items()
            if n in self.transports
        ]  # fmt: skip

    def default_host_or_none(self) -> str | None:
        d = self.settings.default_host
        if d and d in self.transports:
            return d
        return next(iter(self.transports), None)

    def default_host(self) -> str:
        d = self.default_host_or_none()
        if d is None:
            raise ServiceError(
                "unknown_host",
                f"No hosts configured. Add one to {self.settings.config_path}",
                fix="hosts: {casper: {transport: ssh, ssh: casper, python: /path/to/env/bin/python}}",
            )
        return d

    async def connection_status(self, host: str | None = None) -> list[ConnectionStatus]:
        names = [self._host(host)] if host else list(self.transports)
        out = []
        for n in names:
            st = await self.transports[n].status()
            if st.state in ("connected", "local") and st.remote is None and self.cache is not None:
                st.remote, at = self.cache.kv_get_with_time(f"hello:{n}")
                if st.master_age_s is not None and (at is None or time.time() - at > st.master_age_s):
                    # Fetched before this session began: the host may have been updated since (trial S4).
                    with contextlib.suppress(ServiceError):
                        st.remote = await self.engine_().ensure_hello(n, force=True)
            policy = (st.remote or {}).get("policy") or {}
            if st.state in ("connected", "local") and policy.get("configured") is False:
                # Without a remote.yaml the host serves only ledger runs; choosing folders is a local step there.
                note = f"no folders set up yet: on {n}, run `{policy.get('setup_command') or 'credit remote-setup'}`"
                st.detail = f"{st.detail}; {note}" if st.detail else note
            if self._started:
                if st.state in ("needs_login", "unreachable"):
                    self.cache_().set_host_error(n, st.state, st.detail or st.state)
                self._note_conn(n, st.state, st.detail)
            out.append(st)
        return out

    async def describe_system(self, host: str | None = None) -> dict[str, Any]:
        """The remote `hello` result plus the host profile (never secrets)."""
        h = self._host(host)
        hello = await self.engine_().ensure_hello(h, force=True)
        p = self.settings.hosts[h]
        profile = {"name": h, "transport": p.transport, "ssh": p.ssh, "python": p.python,
                   "env_keys": sorted(p.env)}  # fmt: skip
        site = self.engine_().sites.site_of(h)
        return {**hello, "host_profile": profile, "site": site,
                "site_hosts": self.engine_().sites.members(h)}  # fmt: skip

    # =====================================================================
    # learn (cached in kv so they work offline)
    # =====================================================================
    async def _cached_call(self, host: str, key: str, verb: str, req: dict[str, Any]) -> Any:
        try:
            res = await self._remote(host).call(verb, req)
        except ServiceError as e:
            cached = self.cache_().kv_get(f"{verb}:{host}:{key}")
            if cached is not None and self._degrade(host, e):
                return cached
            raise
        self.cache_().kv_set(f"{verb}:{host}:{key}", res)
        return res

    async def list_components(self, host: str | None = None, kind: str | None = None) -> dict[str, Any]:
        h = self._host(host)
        return await self._cached_call(h, f"{kind}", "components", {"kind": kind, "key": None})

    async def describe_component(self, kind: str, key: str, host: str | None = None) -> dict[str, Any]:
        h = self._host(host)
        return await self._cached_call(h, f"{kind}/{key}", "components", {"kind": kind, "key": key})

    async def list_docs(self, host: str | None = None) -> list[str]:
        h = self._host(host)
        res = await self._cached_call(h, "", "docs", {"page": None})
        return list(res.get("pages") or [])

    async def read_doc(self, page: str, host: str | None = None) -> str:
        h = self._host(host)
        res = await self._cached_call(h, page, "docs", {"page": page})
        return str(res.get("text") or "")

    async def list_examples(self, host: str | None = None) -> list[str]:
        """Example configs shipped with CREDIT (remote `examples`)."""
        h = self._host(host)
        res = await self._cached_call(h, "", "examples", {"name": None})
        return list(res.get("examples") or [])

    async def read_example(self, name: str, host: str | None = None) -> str:
        """Text of one example config (remote `examples {name}`)."""
        h = self._host(host)
        res = await self._cached_call(h, name, "examples", {"name": name})
        return str(res.get("text") or "")

    # =====================================================================
    # configs
    # =====================================================================
    @staticmethod
    def _check_result(res: dict[str, Any], path: str | None, deep: bool) -> CheckResult:
        rep = res.get("report") or {}
        findings = [Finding(severity=f.get("severity", "info"), where=str(f.get("where", "")),
                            message=str(f.get("message", "")), fix=f.get("fix")) for f in rep.get("findings") or []]  # fmt: skip
        return CheckResult(
            config=rep.get("config", path),
            errors=int(rep.get("errors", sum(f.severity == "error" for f in findings))),
            warnings=int(rep.get("warnings", sum(f.severity == "warning" for f in findings))),
            findings=findings,
            derived=res.get("derived") or {},
            ran="remote",
            cli=f"credit check -c {path}" + (" --deep" if deep else "") if path else None,
        )

    async def check_config(
        self, path: str | None = None, yaml_text: str | None = None, deep: bool = False, host: str | None = None
    ) -> CheckResult:
        if path is None and yaml_text is None:
            raise ServiceError("bad_request", "check_config needs a path or yaml_text")
        h = self._host(host)
        res = await self._remote(h).check(config=path, yaml=yaml_text, deep=deep)
        return self._check_result(res, path, deep)

    async def _try_check(self, h: str, path: str) -> CheckResult:
        try:
            return await self.check_config(path=path, host=h)
        except ServiceError as e:
            return CheckResult(config=path, errors=0, warnings=0, ran="remote",
                               findings=[Finding(severity="info", where="check",
                                                 message=f"check did not run: {e.code}: {e.message}")])  # fmt: skip

    async def _read_text(self, h: str, path: str) -> tuple[str, str] | None:
        """(text, sha256) of a remote text file, or None when it doesn't exist."""
        chunks: list[str] = []
        off = 0
        sha = ""
        while True:
            try:
                res = await self._remote(h).read(path, offset=off, length=4 * 1048576)
            except ServiceError as e:
                if e.code == "not_found":
                    return None
                raise
            if res.get("encoding") == "base64":
                raise ServiceError("bad_request", f"{path} is not a text file")
            data = res.get("data") or ""
            chunks.append(data)
            sha = res.get("sha256") or sha
            off += len(data.encode())
            if res.get("eof", True) or not data:
                break
        return "".join(chunks), sha

    async def read_config(self, path: str, host: str | None = None) -> ConfigText:
        h = self._host(host)
        got = await self._read_text(h, path)
        if got is None:
            raise ServiceError("not_found", f"{path} not found on {h}")
        return ConfigText(host=h, path=path, text=got[0], sha256=got[1])

    async def edit_config(
        self,
        path: str,
        ops: list[EditOp],
        write: bool = True,
        if_sha256: str | None = None,
        check: bool = True,
        host: str | None = None,
    ) -> EditResult:
        """Apply ops with comment-preserving YAML round-tripping; write via the remote `write` verb."""
        h = self._host(host)
        cur = await self.read_config(path, host=h)
        if if_sha256 and if_sha256 != cur.sha256:
            raise ServiceError("conflict", f"{path} changed: sha256 is {cur.sha256}, expected {if_sha256}",
                               fix="read_config again and redo the edit")  # fmt: skip
        ops = [o if isinstance(o, EditOp) else EditOp.model_validate(o) for o in ops]
        new = apply_ops(cur.text, ops)
        diff = unified_diff(cur.text, new, path)
        sha = cur.sha256
        written = False
        if write and new != cur.text:
            res = await self._remote(h).write(path, new, if_sha256=cur.sha256)
            sha, written = res.get("sha256"), True
        chk = await self._try_check(h, path) if check and (written or not write) and write else None
        if check and not write:
            chk = await self._check_yaml(h, new, path)
        return EditResult(host=h, path=path, diff=diff, written=written, sha256=sha, check=chk)

    async def _check_yaml(self, h: str, text: str, path: str) -> CheckResult:
        try:
            res = await self._remote(h).check(config=None, yaml=text)
            return self._check_result(res, path, False)
        except ServiceError as e:
            return CheckResult(config=path, errors=0, warnings=0, ran="remote",
                               findings=[Finding(severity="info", where="check",
                                                 message=f"check did not run: {e.code}: {e.message}")])  # fmt: skip

    async def create_config(
        self, path: str, state: dict[str, Any], write: bool = True, host: str | None = None
    ) -> EditResult:
        """Non-interactive `credit begin`: remote `build_config`, then (optionally) write and check."""
        h = self._host(host)
        res = await self._remote(h).build_config(state=state, path=path, write=False)
        text = str(res.get("yaml") or "")
        sha = None
        chk = None
        if write:
            w = await self._remote(h).write(path, text, if_sha256=None)
            sha = w.get("sha256")
            chk = await self._try_check(h, path)
        return EditResult(host=h, path=path, diff=unified_diff("", text, path), written=write, sha256=sha, check=chk)

    async def copy_template(self, name: str, dest: str, check: bool = True, host: str | None = None) -> EditResult:
        """Copy an example config to `dest` (must not exist), then optionally check it (`credit init`)."""
        h = self._host(host)
        res = await self._remote(h).call("examples", {"name": name})
        text = str(res.get("text") or "")
        w = await self._remote(h).write(dest, text, if_sha256=None)
        chk = await self._try_check(h, dest) if check else None
        return EditResult(host=h, path=dest, diff=unified_diff("", text, dest), written=True,
                          sha256=w.get("sha256"), check=chk, cli=f"credit init --example {name} -o {dest}")  # fmt: skip

    async def convert_config(
        self, path: str, output: str | None = None, answers: dict[str, Any] | None = None, host: str | None = None
    ) -> EditResult:
        """gen1 -> gen2 conversion (remote `convert`); may raise unsupported."""
        h = self._host(host)
        res = await self._remote(h).call("convert", {"config": path, "output": output, "answers": answers or {}})
        out = str(res.get("output") or res.get("path") or output or path)
        text = res.get("yaml") or res.get("text")
        if text is None:
            got = await self._read_text(h, out)
            text = got[0] if got else ""
        old = await self._read_text(h, path)
        return EditResult(host=h, path=out, diff=unified_diff(old[0] if old else "", str(text), out),
                          written=bool(res.get("written", True)), sha256=res.get("sha256"))  # fmt: skip

    # =====================================================================
    # runs: plan / start / resume / cancel / adopt
    # =====================================================================
    async def plan_run(
        self,
        kind: RunKind,
        config: str,
        scheduler: Literal["pbs", "slurm", "local"] = "pbs",
        cluster: str | None = None,
        options: dict[str, Any] | None = None,
        host: str | None = None,
    ) -> Plan:
        h = self._host(host)
        opts = dict(options or {})
        opts.pop("created_by", None)  # A1.2: created_by only goes to submit
        remote_plan = await self._remote(h).plan(kind, config, scheduler, cluster, opts)
        plan = self.planner_().store(h, remote_plan)
        plan.budget = await self._plan_budget(h, plan.gpu_hours_estimate)
        return plan

    async def _plan_budget(self, h: str, estimate: float | None) -> PlanBudget | None:
        """The plan's standing against ``hello.policy`` budgets (best effort: None without a policy)."""
        try:
            pol = (await self.engine_().ensure_hello(h)).get("policy")
        except Exception:
            return None
        if not isinstance(pol, dict):
            return None
        b = pol.get("budgets") or {}

        def num(v: Any) -> float | None:
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        per_plan, per_day = num(b.get("max_gpu_hours_per_plan")), num(b.get("max_gpu_hours_per_day"))
        used, est = num(pol.get("used_gpu_hours_24h")), num(estimate)
        return PlanBudget(per_plan=per_plan, per_day=per_day, used_24h=used,
                          over_plan=est is not None and per_plan is not None and est > per_plan,
                          over_day=est is not None and per_day is not None and (used or 0.0) + est > per_day)  # fmt: skip

    async def start_run(self, plan_id: str, created_by: str = "mcp", confirm_gpu_hours: float | None = None,
                        pinned: dict[str, Any] | None = None) -> RunSnapshot:  # fmt: skip
        """Submit a plan. ``confirm_gpu_hours`` is set only from a person's typed confirmation in the studio;
        ``pinned`` (request and hashes as shown for approval) makes the submit refuse a plan that changed since."""
        uncertain_key = f"submit_uncertain:{plan_id}"
        uncertain = self.cache_().kv_get(uncertain_key)
        if uncertain:
            # A previous submit of this plan timed out or lost the link: it may have gone through (or still be
            # running on the host). Look before submitting again.
            await self.engine_().sync(uncertain["host"], run_ids=[uncertain["run_id"]], ledger=True)
            if self.cache_().run_row(uncertain["run_id"]) is not None:
                self.cache_().kv_set(uncertain_key, None)
                self.planner_().consume(plan_id)
                snap = self._snapshot(uncertain["run_id"])
                snap.health_notes.append("This plan had already been submitted; showing the existing run.")
                return snap
        h, remote_plan, plan = self.planner_().load(plan_id)
        if pinned is not None:  # S4: submit exactly the plan the person approved, or nothing
            now = {"request": remote_plan.get("request"), "config_sha256": remote_plan.get("config_sha256"),
                   "scripts_sha256": list(remote_plan.get("scripts_sha256") or [])}  # fmt: skip
            if any(now[k] != pinned.get(k) for k in now):
                raise ServiceError("conflict", f"Plan {plan_id} changed after it was shown for approval; nothing was "
                                   "submitted.", fix="Plan again and approve the new plan.")  # fmt: skip
        req = self.planner_().submit_request(remote_plan, created_by)
        if confirm_gpu_hours is not None:  # typed by a person in CREDIT Studio, for a plan over the per-plan budget
            req["confirm_gpu_hours"] = float(confirm_gpu_hours)
        timeout_s = SUBMIT_BASE_TIMEOUT_S + SUBMIT_PER_JOB_TIMEOUT_S * max(1, len(plan.jobs))
        try:
            res = await self._remote(h).call("submit", req, timeout_s=timeout_s)
        except ServiceError as e:
            if e.code == "unreachable":
                self.cache_().kv_set(uncertain_key, {"host": h, "run_id": plan.run_id})
                raise ServiceError(
                    "unreachable",
                    f"{e.message}. The submit may have reached {h} and may still be running there. Calling "
                    f"start_run({plan_id}) again checks for the run first and never submits it twice.",
                    fix=e.fix, data={**e.data, "run_id": plan.run_id, "plan_id": plan_id},
                ) from e
            if e.code == "conflict" and "submit in progress" in e.message.lower():
                raise ServiceError(
                    "conflict",
                    f"A submit of run {plan.run_id} is already in progress on {h}. Wait a minute, then sync() or "
                    f"get_run('{plan.run_id}') to see it; don't start the plan again.",
                    fix=f"get_run('{plan.run_id}')", data={**e.data, "run_id": plan.run_id},
                ) from e
            raise
        self.cache_().kv_set(uncertain_key, None)
        run_id = str(res.get("run_id") or plan.run_id)
        jobs = res.get("jobs") or []
        raw_errors = list(res.get("errors") or [])
        errors = [str(e.get("message") or e) if isinstance(e, dict) else str(e) for e in raw_errors]
        if raw_errors:
            first = next((e for e in raw_errors if isinstance(e, dict) and e.get("code") == "partial_submit"), None)
            rec = {"errors": errors, "submitted": len(jobs), "planned": len(plan.jobs)}
            if first:
                rec.update({k: v for k, v in first.items() if k != "code"})
            self.cache_().kv_set(f"partial_submit:{run_id}", rec)
        self.planner_().consume(plan_id)
        try:
            await self.engine_().sync(h, run_ids=[run_id])
        except ServiceError as e:
            self._offline(h, e)
        if self.cache_().run_row(run_id) is None:
            self.cache_().upsert_ledger_entry(h, {"run_id": run_id, "run_dir": plan.run_dir, "kind": plan.kind,
                                                  "name": plan.name, "config": plan.config, "save_loc": plan.save_loc,
                                                  "created": iso(self.clock()), "created_by": created_by})  # fmt: skip
        if errors and not jobs:
            raise ServiceError("scheduler_error", "No job was submitted: " + "; ".join(errors),
                               data={"run_id": run_id, "errors": errors})  # fmt: skip
        snap = self._snapshot(run_id)
        if res.get("already_submitted"):
            snap.health_notes.append("This plan had already been submitted; showing the existing run.")
        return snap

    async def resume_run(self, run_id: str, options: dict[str, Any] | None = None) -> Plan:
        """Plan a new run continuing a train run (`resume_from`, CONTRACTS A1.7); goes through start_run."""
        row = self._run_row(run_id)
        snap = self._snapshot(run_id)
        if snap.kind != "train":
            raise ServiceError("bad_request", f"{run_id} is a {snap.kind} run; only train runs can be resumed")
        if snap.state in ("running", "queued"):
            raise ServiceError("conflict", f"{run_id} is still {snap.state}; cancel it or wait before resuming")
        t = snap.target or {}
        opts: dict[str, Any] = {k: t.get(k) for k in ("gpus", "nodes", "cpus", "mem", "walltime", "account", "queue",
                                                      "gpu_type") if t.get(k) is not None}  # fmt: skip
        opts.update(options or {})
        opts["resume_from"] = run_id
        opts["reload"] = True
        run_dir = (row.get("ledger") or {}).get("run_dir") or snap.run_dir
        config = f"{run_dir}/config.yml" if run_dir else (snap.config or "")
        plan = await self.plan_run("train", config, scheduler=t.get("scheduler") or "pbs", cluster=t.get("cluster"),
                                   options=opts, host=self._run_host(run_id))  # fmt: skip
        if not plan.parent_run_id:
            plan.parent_run_id = run_id
        return plan

    async def cancel_run(self, run_id: str, scope: Literal["all", "pending"] = "all") -> CancelResult:
        h = self._run_host(run_id)
        res = await self._remote(h).cancel(run_id, scope)
        with contextlib.suppress(ServiceError):
            await self.engine_().sync(h, run_ids=[run_id])
        cancelled = [str(x) for x in res.get("cancelled") or []]
        target = ((self.cache_().run_row(run_id) or {}).get("run_json") or {}).get("target") or {}
        return CancelResult(run_id=run_id, cancelled=cancelled,
                            errors={str(k): str(v) for k, v in (res.get("errors") or {}).items()},
                            cli=cancel_cli(str(target.get("scheduler") or "pbs"), cancelled))  # fmt: skip

    async def adopt_run(
        self,
        save_loc: str,
        config: str | None = None,
        kind: RunKind = "train",
        name: str | None = None,
        job_ids: list[str] | None = None,
        scheduler: Literal["pbs", "slurm", "local"] = "pbs",
        host: str | None = None,
    ) -> RunSnapshot:
        h = self._host(host)
        res = await self._remote(h).adopt(save_loc=save_loc, config=config, kind=kind, name=name,
                                          job_ids=list(job_ids or []), scheduler=scheduler)  # fmt: skip
        run_id = str(res["run_id"])
        await self.engine_().sync(h, run_ids=[run_id])
        return self._snapshot(run_id)

    # =====================================================================
    # runs: read
    # =====================================================================
    def _fresh(self, row: dict[str, Any], max_age_s: float | None) -> bool:
        if max_age_s is None:
            return True
        ch = self.channels.get(row["host"])
        if ch is not None and row["run_id"] in ch.active and ch.status == "connected":
            return True
        synced = row.get("synced_at")
        return synced is not None and (time.time() - synced) <= max_age_s

    def _snapshot(self, run_id: str, stale: bool | None = None) -> RunSnapshot:
        snap = self.engine_().snapshot(run_id)
        if snap is None:
            raise ServiceError("unknown_run", f"Unknown run {run_id!r}")
        if stale is not None:
            snap.stale = stale or snap.stale
        return snap

    async def _refresh_runs(self, host: str, run_ids: list[str] | None) -> bool:
        """Sync; returns False (and records the failure) when the host can't be reached."""
        try:
            await self.engine_().sync(host, run_ids=run_ids)
            self._note_conn(host, "connected")
            return True
        except ServiceError as e:
            if e.code in OFFLINE_CODES:
                self._offline(host, e)
                return False
            raise

    async def get_run(self, run_id: str, max_age_s: float | None = 60) -> RunSnapshot:
        """Served from the cache when synced within ``max_age_s`` (None: cache only), else synced first; when the
        host can't be reached, the cached snapshot comes back with ``stale=True``. Raises ``unknown_run``."""
        row = self.cache_().run_row(run_id)
        if row is None:
            # Maybe a run the ledger knows but we haven't seen yet.
            for h in self.transports:
                with contextlib.suppress(ServiceError):
                    await self.engine_().sync(h, run_ids=[])
                if self.cache_().run_row(run_id) is not None:
                    break
            row = self._run_row(run_id)
        if row.get("removed"):
            raise ServiceError("unknown_run", f"Run {run_id!r} was removed from the ledger")
        stale = False
        if not self._fresh(row, max_age_s):
            stale = not await self._refresh_runs(self._run_host(run_id), [run_id])
        return self._snapshot(run_id, stale=stale)

    # =====================================================================
    # approvals (S4, DESIGN §10.4): actions a person approves in CREDIT Studio
    # =====================================================================
    # Pending approvals live only in the studio process's memory: nothing on disk (where any same-user process could
    # write) can create or alter one. Other processes ask the studio over HTTP, and the studio builds what the
    # person sees from its own data.
    def approval_host(self, action: str, args: dict[str, Any]) -> str:
        """The host an approvable action would act on."""
        if action not in APPROVAL_ACTIONS:
            raise ServiceError("bad_request", f"{action!r} is not an approvable action")
        if action == "start_run":
            rec = self.cache_().get_plan(str(args.get("plan_id")))
            if rec is None:
                self.planner_().load(str(args.get("plan_id")))  # raises plan_expired with the usual text
            return self._host(rec["host"])
        if action == "cancel_run":
            return self._run_host(str(args.get("run_id")))
        return self._host(args.get("host"))

    def host_transport(self, host: str) -> str:
        """``inproc`` | ``ssh`` | ``local``."""
        h = self._host(host)
        prof = self.settings.hosts.get(h)
        return prof.transport if prof else str(getattr(self.transports[h], "kind", "ssh"))

    async def _approval_summary(self, action: str, args: dict[str, Any], h: str) -> dict[str, Any]:
        """What the person sees, built here from the plan, the files and the run (never from the model's words).
        ``pin`` is what must still hold when they approve."""
        if action == "start_run":
            _, remote_plan, plan = self.planner_().load(str(args["plan_id"]))
            hashes = list(remote_plan.get("scripts_sha256") or [])
            shown = [hashlib.sha256(j.script.encode()).hexdigest() for j in plan.jobs]
            if shown != hashes:  # the scripts on screen must be the ones HPC will re-plan and compare against
                raise ServiceError("conflict", "The stored plan's scripts don't match their hashes; plan again.")
            tgt = plan.target or {}
            where = "/".join(str(tgt[k]) for k in ("cluster", "queue") if tgt.get(k)) or h
            gpu = plan.gpu_hours_estimate
            plan.budget = await self._plan_budget(h, gpu)
            n = len(plan.jobs)
            title = (f"Submit {n} job{'s' if n != 1 else ''}" + (f", ~{gpu:g} GPU-hours" if gpu is not None else "")
                     + f", to {where}" + (f" (account {tgt['account']})" if tgt.get("account") else ""))  # fmt: skip
            pin = {"request": remote_plan.get("request"), "scripts_sha256": hashes,
                   "config_sha256": remote_plan.get("config_sha256")}  # fmt: skip
            return {"title": title, "plan": plan.model_dump(mode="json"), "gpu_hours": gpu, "pin": pin}
        if action == "cancel_run":
            snap = self._snapshot(str(args["run_id"]))
            jobs = [j.job_id for j in snap.jobs if j.state in ("queued", "held", "running", "unknown")]
            return {"title": f"Cancel run {snap.name} ({snap.state}; {len(jobs)} live job(s) now)",
                    "run_id": snap.run_id, "jobs": jobs, "scope": args.get("scope", "all")}  # fmt: skip
        if action == "adopt_run":
            return {"title": f"Adopt {args.get('save_loc')} as a {args.get('kind') or 'train'} run on {h}",
                    "args": args}  # fmt: skip
        if action == "edit_config":
            prev = await self.edit_config(args["path"], args["ops"], write=False, if_sha256=args.get("if_sha256"),
                                          check=False, host=h)  # fmt: skip
            # Pin the file the person saw: the write is refused if it changes before they approve.
            return {"title": f"Edit {args['path']} on {h}", "diff": prev.diff, "pin": {"if_sha256": prev.sha256}}
        if action == "create_config":
            prev = await self.create_config(args["path"], args.get("state") or {}, write=False, host=h)
            return {"title": f"Create {args['path']} on {h}", "diff": prev.diff}
        if action == "copy_template":
            return {"title": f"Copy example {args.get('name')} to {args.get('dest')} on {h}"}
        return {"title": f"Convert {args.get('path')} to a gen2 config"
                         + (f" at {args['output']}" if args.get("output") else "") + f" on {h}"}  # fmt: skip

    async def request_approval(self, action: str, args: dict[str, Any], requested_by: str = "mcp") -> dict[str, Any]:
        """Queue an action for a person to approve in CREDIT Studio. Returns the pending approval: ``{approval_id,
        action, host, args, summary, state: pending, created_at, expires_at, ...}``."""
        if not self.studio:
            return await self._studio_api("POST", "/api/approvals",
                                          {"action": action, "args": args, "requested_by": requested_by})
        if action not in APPROVAL_ACTIONS:
            raise ServiceError("bad_request", f"{action!r} is not an approvable action")
        args = _jsonable(args)
        extra = set(args) - set(APPROVAL_ARGS[action])
        if extra:
            raise ServiceError("bad_request", f"unexpected arguments for {action}: {', '.join(sorted(extra))}")
        for a in self._approvals.values():  # a retried tool call joins the pending approval
            if (a["state"] == "pending" and a["action"] == action and a["args"] == args
                    and time.time() < a["expires_at"]):  # fmt: skip
                return self._approval_view(a)
        h = self.approval_host(action, args)
        summary = await self._approval_summary(action, args, h)
        now = time.time()
        expires = now + APPROVAL_TTL_S
        if action == "start_run":
            expires = min(expires, float((self.cache_().get_plan(args["plan_id"]) or {}).get("expires_at") or expires))
        a = {"approval_id": "appr-" + secrets.token_hex(6), "action": action, "host": h, "args": args,
             "summary": summary, "state": "pending", "requested_by": requested_by, "created_at": now,
             "expires_at": expires, "decided_at": None, "decided_by": None, "result": None, "error": None}  # fmt: skip
        self._approvals = {k: v for k, v in self._approvals.items() if v["created_at"] > now - 86400}
        self._approvals[a["approval_id"]] = a
        self.engine_().emit(None, h, "approval.requested", {"approval_id": a["approval_id"], "action": action,
                                                             "title": summary.get("title")})  # fmt: skip
        return self._approval_view(a)

    def _approval_view(self, a: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in a.items() if k != "summary"}
        out["summary"] = {k: v for k, v in (a.get("summary") or {}).items() if k != "pin"}
        if out["state"] == "pending" and time.time() >= a["expires_at"]:
            out["state"] = "expired"
        out["approve_url"] = (self.studio_url.rstrip("/") + "/#approvals") if self.studio_url else None
        return out

    async def get_approval(self, approval_id: str) -> dict[str, Any]:
        """``state``: pending | running | done | failed | rejected | expired; ``result`` / ``error`` when finished.
        Approvals live in the studio's memory; other processes ask it over HTTP."""
        if not self.studio:
            return await self._studio_api("GET", f"/api/approvals/{approval_id}")
        a = self._approvals.get(approval_id)
        if a is None:
            raise ServiceError("not_found", f"Unknown approval {approval_id!r} (pending approvals end with the studio)")
        return self._approval_view(a)

    async def list_approvals(self, states: list[str] | None = None) -> list[dict[str, Any]]:
        if not self.studio:
            return await self._studio_api("GET", "/api/approvals" + (f"?states={','.join(states)}" if states else ""))
        rows = [self._approval_view(a) for a in sorted(self._approvals.values(), key=lambda a: -a["created_at"])]
        return [a for a in rows if not states or a["state"] in states]

    async def decide_approval(self, approval_id: str, approve: bool, confirm_gpu_hours: float | None = None,
                              decided_by: str = "studio") -> dict[str, Any]:  # fmt: skip
        """Approve (and run) or reject a pending approval. Only CREDIT Studio's browser session calls this."""
        if not self.studio:
            raise ServiceError("approval_required", "Only CREDIT Studio's browser tab can approve.")
        a = self._approvals.get(approval_id)
        if a is None:
            raise ServiceError("not_found", f"Unknown approval {approval_id!r}")
        state = self._approval_view(a)["state"]
        if state != "pending" or a["action"] not in APPROVAL_ACTIONS:
            raise ServiceError("conflict", f"Approval {approval_id} is {state}, not pending.")
        a.update(state="running" if approve else "rejected", decided_at=time.time(), decided_by=decided_by)
        self.engine_().emit(None, a["host"], "approval.decided", {"approval_id": approval_id, "approved": approve})
        if not approve:
            return self._approval_view(a)
        kwargs = dict(a["args"])
        pin = (a.get("summary") or {}).get("pin") or {}
        if a["action"] == "start_run":
            kwargs["pinned"] = pin
            if confirm_gpu_hours is not None:
                kwargs["confirm_gpu_hours"] = confirm_gpu_hours
        elif a["action"] == "edit_config" and pin.get("if_sha256"):
            kwargs["if_sha256"] = pin["if_sha256"]
        try:
            res = await getattr(self, a["action"])(**kwargs)
        except ServiceError as e:
            err = {"code": e.code, "message": e.message, "fix": e.fix, "data": _jsonable(e.data)}
            per_plan = e.code == "over_budget" and e.data.get("kind") == "per_plan"
            # Only the per-plan limit takes a typed confirmation; the person can try again with it.
            a.update(state="pending" if per_plan and confirm_gpu_hours is None else "failed", error=err)
        else:
            a.update(state="done", result=_jsonable(res), error=None)
        self.engine_().emit(None, a["host"], "approval.finished", {"approval_id": approval_id})
        return self._approval_view(a)

    async def wait_approval(self, approval_id: str, timeout_s: float = 240,
                            progress: ProgressCallback | None = None) -> dict[str, Any]:  # fmt: skip
        """Wait until a person decides (and the action finishes), or ``timeout_s``; returns the approval."""
        t0 = time.monotonic()
        last_progress = -PROGRESS_EVERY_S
        while True:
            a = await self.get_approval(approval_id)
            elapsed = time.monotonic() - t0
            if a["state"] in ("done", "failed", "rejected", "expired") or elapsed >= timeout_s:
                return a
            if progress is not None and elapsed - last_progress >= PROGRESS_EVERY_S:
                last_progress = elapsed
                with contextlib.suppress(Exception):
                    await progress(elapsed, timeout_s, f"waiting for approval {approval_id} in CREDIT Studio")
            await asyncio.sleep(min(1.0 if not self.studio else 0.25, max(0.01, timeout_s - elapsed)))

    # ---- the bridge between agents and CREDIT Studio (Amendment 10) ---------------------------------------
    def _unseen(self) -> dict[str, Any]:
        seen = int(self.cache_().kv_get(SEEN_KEY, 0) or 0)
        rows = self.cache_().activity_after(seen, actor="user")
        last = rows[-1] if rows else None
        return {"unseen": len(rows), "latest_user": last["id"] if last else seen,
                "latest_text": last["text"] if last else None}  # fmt: skip

    async def record_activity(self, actor: Literal["user", "agent"], kind: str, text: str, *, key: str | None = None,
                              run_id: str | None = None, save_loc: str | None = None, path: str | None = None,
                              host: str | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Add to the studio's activity log. Returns ``{id, unseen, latest_user, latest_text}``: the user entries an
        agent hasn't read. Outside the studio it asks the studio over HTTP (as an agent) and never raises."""
        refs = {"run_id": run_id, "save_loc": save_loc, "path": path, "host": host}
        if not self.studio:
            body = {"kind": kind, "text": text, "key": key, "data": data or {}, **refs}
            try:  # the studio decides the actor from our token: always "agent"
                return dict(await self._studio_api("POST", "/api/activity", body, timeout_s=3))
            except ServiceError:
                return {"id": None, "unseen": 0, "latest_user": 0, "latest_text": None}
        seen = int(self.cache_().kv_get(SEEN_KEY, 0) or 0)
        key = key or f"{kind}:{run_id or save_loc or path or host or ''}"
        new_id = self.cache_().add_activity(actor, kind, key, text, refs, _jsonable(data or {}), time.time(),
                                            no_coalesce_upto=seen if actor == "user" else 0)  # fmt: skip
        return {"id": new_id, **self._unseen()}

    async def list_activity(self, limit: int = 200, before: int | None = None) -> ActivityPage:
        if not self.studio:
            q = f"?limit={int(limit)}" + (f"&before={int(before)}" if before is not None else "")
            return ActivityPage.model_validate(await self._studio_api("GET", "/api/activity" + q))
        rows = self.cache_().activity_page(max(1, min(int(limit), 500)), before)
        return ActivityPage(entries=[_entry(r) for r in rows],
                            seen_up_to=int(self.cache_().kv_get(SEEN_KEY, 0) or 0))  # fmt: skip

    async def set_focus(self, focus: dict[str, Any]) -> None:
        """What the studio's browser tab shows now. Only the studio's browser session calls this."""
        if not self.studio:
            raise ServiceError("unsupported", "Only CREDIT Studio's browser tab reports what it shows.")
        self._focus = StudioFocus.model_validate({**focus, "updated_at": self.clock()}).model_dump(mode="json")
        self._focus_at = time.time()

    def _gui_open(self) -> bool:
        return bool(self._focus and self._focus.get("visible") and time.time() - self._focus_at <= GUI_OPEN_S)

    async def studio_context(self, mark_seen: bool = True, limit: int = 30) -> StudioContext:
        """The focus and the user's entries since an agent last looked; ``mark_seen`` moves the seen cursor."""
        if not self.studio:
            try:
                q = f"?mark_seen={'1' if mark_seen else '0'}&limit={int(limit)}"
                return StudioContext.model_validate(await self._studio_api("GET", "/api/studio/context" + q))
            except ServiceError as e:
                if e.code != "needs_studio":
                    raise
                return StudioContext(studio=False, gui_open=False)
        seen = int(self.cache_().kv_get(SEEN_KEY, 0) or 0)
        rows = self.cache_().activity_after(seen, actor="user")
        shown = rows[-max(1, int(limit)):] if rows else []
        if mark_seen and rows:
            seen = int(rows[-1]["id"])
            self.cache_().kv_set(SEEN_KEY, seen)
        focus = StudioFocus.model_validate(self._focus) if self._focus else None
        g = self._guide
        return StudioContext(studio=True, gui_open=self._gui_open(), focus=focus, activity=[_entry(r) for r in shown],
                             unseen=len(rows), more=len(rows) - len(shown), seen_up_to=seen,
                             guide=g if (g.steps or g.done or g.stopped) else None)  # fmt: skip

    async def show_in_studio(self, run_id: str | None = None, save_loc: str | None = None, tab: str | None = None,
                             note: str = "") -> dict[str, Any]:
        """Ask the GUI to show a banner pointing at a run or experiment. Returns ``{shown, gui_open}``."""
        if not self.studio:
            body = {"run_id": run_id, "save_loc": save_loc, "tab": tab, "note": note}
            return dict(await self._studio_api("POST", "/api/studio/show", body, timeout_s=10))
        if not run_id and not save_loc:
            raise ServiceError("bad_request", "Say what to show: a run_id or a save_loc.")
        if tab is not None and tab not in SHOW_TABS:
            raise ServiceError("bad_request", f"tab must be one of {', '.join(SHOW_TABS)}")
        host = None
        if run_id:
            row = self.cache_().run_row(run_id)
            if row is None:
                raise ServiceError("unknown_run", f"Unknown run {run_id!r}.", fix="list_runs shows the runs.")
            host = row["host"]
            save_loc = save_loc or ((row.get("snapshot") or {}).get("save_loc"))
        note = " ".join(str(note or "").split())[:500]
        self.engine_().emit(None, host, "studio.show", {"run_id": run_id, "save_loc": save_loc, "tab": tab,
                                                        "note": note})  # fmt: skip
        return {"shown": True, "gui_open": self._gui_open(), "studio_url": self.studio_url}

    # ---- Claude's guide: a stack of GUI elements for the user to click (Amendment 11) -------------------------
    def _guide_changed(self) -> GuideState:
        self.engine_().emit(None, None, "studio.guide", self._guide.model_dump(mode="json"))
        return self._guide

    async def get_guide(self) -> GuideState:
        if not self.studio:
            return GuideState.model_validate(await self._studio_api("GET", "/api/studio/guide"))
        return self._guide

    def _guide_step(self, s: GuideStepIn) -> GuideStep:
        t = s.target.strip()
        if t not in GUIDE_FIXED_TARGETS and not GUIDE_TARGET.match(t):
            raise ServiceError("bad_request", f"Unknown guide target {t!r}.",
                               fix="Use one of the targets listed in guide_user's description.")  # fmt: skip
        save_loc = s.save_loc
        if s.run_id:
            row = self.cache_().run_row(s.run_id)
            if row is None:
                raise ServiceError("unknown_run", f"Unknown run {s.run_id!r}.", fix="list_runs shows the runs.")
            save_loc = save_loc or (row.get("snapshot") or {}).get("save_loc")
        if t == "experiment" and not (save_loc or s.run_id):
            raise ServiceError("bad_request", "An `experiment` step needs a save_loc or a run_id.")
        return GuideStep(id="g-" + secrets.token_hex(4), target=t, note=" ".join(s.note.split())[:200],
                         save_loc=save_loc, run_id=s.run_id)  # fmt: skip

    async def set_guide(self, steps: list[GuideStepIn], mode: Literal["replace", "push"] = "replace") -> GuideState:
        """Claude's guide: a stack of GUI elements for the user to click, the top first. ``push`` puts the new steps
        on top of the current ones (a detour); ``replace`` starts over. No steps clears it."""
        steps = [GuideStepIn.model_validate(x) for x in steps]
        if not self.studio:
            body = {"steps": [x.model_dump(mode="json") for x in steps], "mode": mode}
            return GuideState.model_validate(await self._studio_api("PUT", "/api/studio/guide", body))
        new = [self._guide_step(x) for x in steps]
        if mode == "push":
            stack = new + self._guide.steps
            if len(stack) > GUIDE_MAX_STEPS:
                raise ServiceError("bad_request", f"A guide holds at most {GUIDE_MAX_STEPS} steps.")
            self._guide = self._guide.model_copy(update={"steps": stack, "stopped": False})
        else:
            if len(new) > GUIDE_MAX_STEPS:
                raise ServiceError("bad_request", f"A guide holds at most {GUIDE_MAX_STEPS} steps.")
            self._guide = GuideState(steps=new)
        return self._guide_changed()

    async def pop_guide(self, step_id: str, how: Literal["clicked", "skipped"] = "clicked") -> GuideState:
        """The user clicked (or skipped) the top step. A stale id (not the top) changes nothing. Studio session only."""
        if not self.studio:
            raise ServiceError("unsupported", "Only CREDIT Studio's browser tab follows a guide.")
        g = self._guide
        if not g.steps or g.steps[0].id != step_id:
            return g  # a second click, or a step Claude already replaced
        self._guide = g.model_copy(update={"steps": g.steps[1:], "done": g.done + 1,
                                           "skipped": g.skipped + (how == "skipped")})  # fmt: skip
        return self._guide_changed()

    async def clear_guide(self, by_user: bool = False) -> GuideState:
        if not self.studio:
            return GuideState.model_validate(await self._studio_api("DELETE", "/api/studio/guide"))
        self._guide = GuideState(done=self._guide.done, skipped=self._guide.skipped,
                                 stopped=by_user and bool(self._guide.steps))  # fmt: skip
        return self._guide_changed()

    async def _studio_api(self, method: str, path: str, body: dict[str, Any] | None = None,
                          timeout_s: float = 60) -> Any:  # fmt: skip
        """Call the running CREDIT Studio with the bearer token (this process isn't the studio)."""
        info = read_studio_info(self.settings.home)
        try:
            token = self.settings.token_path.read_text().strip()
        except OSError:
            token = ""
        if info is None or not token:
            raise ServiceError("needs_studio", "Approvals happen in CREDIT Studio, which isn't running.",
                               fix="Ask the user to start it (run: credit-studio), open its link, then try again.")
        factory = self._studio_client_factory or _default_studio_client
        try:
            async with factory(timeout_s) as client:
                resp = await client.request(method, info["url"].rstrip("/") + path, json=body,
                                            headers={"Authorization": f"Bearer {token}"})  # fmt: skip
        except Exception as e:
            raise ServiceError("needs_studio", f"CREDIT Studio did not answer ({type(e).__name__}).",
                               fix="Check that credit-studio is running.") from None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code == 200:
            return data
        err = (data or {}).get("error") if isinstance(data, dict) else None
        err = err if isinstance(err, dict) else {}
        raise ServiceError(str(err.get("code") or "internal"), str(err.get("message") or f"HTTP {resp.status_code}"),
                           fix=err.get("fix"), data=err.get("data") or {})  # fmt: skip

    async def list_runs(
        self, host: str | None = None, states: list[str] | None = None, max_age_s: float | None = 300
    ) -> list[RunSnapshot]:
        """Runs of `host` (default: all). Each host's site is synced first unless its last good sync is younger than
        ``max_age_s`` (None: cache only); an unreachable host's runs come back from the cache with ``stale=True``."""
        hosts = [self._host(host)] if host else list(self.transports)
        stale_hosts: set[str] = set()
        done_sites: set[str] = set()
        for h in hosts:
            site = self.engine_().sites.site_of(h)
            st = self.cache_().host_state(f"site:{site}")
            fresh = max_age_s is None or (st.get("last_ok") and time.time() - st["last_ok"] <= max_age_s)
            if fresh or site in done_sites:
                if self._host_failing(h):
                    stale_hosts.add(h)
                continue
            if await self._refresh_runs(h, None):
                done_sites.add(self.engine_().sites.site_of(h))
            else:
                stale_hosts.add(h)
        out = []
        site_hosts = {m for h in hosts for m in self.engine_().sites.members(h)}
        for row in self.cache_().run_rows():
            if row["host"] not in site_hosts and row["host"] not in hosts:
                continue
            snap = None
            stored = row.get("snapshot")
            final = bool(stored) and stored.get("state") in FINAL_STATES
            if final and stored.keys() >= SNAPSHOT_FIELDS:
                with contextlib.suppress(Exception):
                    snap = settle_job_views(RunSnapshot.model_validate(stored))
            if snap is None:
                snap = self.engine_().snapshot(row["run_id"])
                if snap is not None and final:
                    # Stored by a version without some field (epoch_tail, say): a finished run isn't synced
                    # again, so store it now, or it would be derived again on every listing.
                    self.cache_().set_snapshot(row["run_id"], {**snap.model_dump(mode="json"), "stale": False})
            if snap is None:
                continue
            snap.stale = snap.stale or row["host"] in stale_hosts or self._host_failing(row["host"])
            if snap.state in FINAL_STATES and not snap.stale:
                # A finished run doesn't change, so its state is as current as the host's last good sync (which
                # re-listed it), not as old as its last change.
                last_ok = parse_ts(self.cache_().host_state(f"site:{self.engine_().sites.site_of(row['host'])}")
                                   .get("last_ok"))  # fmt: skip
                if last_ok and (snap.as_of is None or last_ok > snap.as_of):
                    snap.as_of = last_ok
            if states and snap.state not in states:
                continue
            out.append(snap)
        return out

    async def list_experiments(self, host: str | None = None, max_age_s: float | None = 300) -> list[Experiment]:
        """The runs of ``list_runs`` grouped by ``save_loc``, needs-you first (core/experiments.py). Approvals live in
        the studio's memory: another process asks it, and without a studio no approval counts."""
        runs = await self.list_runs(host=host, max_age_s=max_age_s)
        try:
            approvals = await self.list_approvals(["pending", "running"])
        except ServiceError:
            approvals = []
        return group_experiments(runs, approvals)

    async def sync(self, host: str | None = None, run_ids: list[str] | None = None) -> list[SyncReport]:
        reports: list[SyncReport] = []
        if run_ids:
            by_host: dict[str, list[str]] = {}
            for r in run_ids:
                by_host.setdefault(self._run_host(r), []).append(r)
            targets = list(by_host.items())
        elif host:
            targets = [(self._host(host), None)]
        else:
            targets = []
            for group in self.engine_().sites.groups():
                targets.append((group[0], None))
        for h, ids in targets:
            try:
                reports.append(await self.engine_().sync(h, run_ids=ids))
                self._note_conn(h, "connected")
            except ServiceError as e:
                self._offline(h, e)
                # Site fallback: another profile of the same site may be reachable.
                done = False
                if ids is None:
                    for alt in self.engine_().sites.members(h):
                        if alt == h:
                            continue
                        with contextlib.suppress(ServiceError):
                            reports.append(await self.engine_().sync(alt))
                            done = True
                            break
                if not done:
                    reports.append(SyncReport(host=h, as_of=None, runs_updated=0, new_runs=0, events=0,
                                              errors=[f"{e.code}: {e.message}"]))  # fmt: skip
        return reports

    async def get_events(
        self, run_id: str | None = None, after: int = 0, types: list[str] | None = None, limit: int = 500
    ) -> EventPage:
        """Events from the local cache (no HPC round trip)."""
        evs = self.cache_().events_after(after, [run_id] if run_id else None, types, limit)
        out = [self._local_event(e) for e in evs]
        return EventPage(events=out, next_after=out[-1].seq if out else after)

    @staticmethod
    def _local_event(e: dict[str, Any]) -> LocalEvent:
        ts = parse_ts(e.get("ts")) or utcnow()
        data = dict(e.get("data") or {})
        return LocalEvent(seq=e["seq"], run_id=e.get("run_id"), host=e.get("host"), ts=ts, type=e["type"],
                          src=e.get("src"), data=data)  # fmt: skip

    async def get_metrics(
        self,
        run_id: str,
        source: Literal["epoch", "progress"] = "epoch",
        columns: list[str] | None = None,
        buckets: int = 1500,
        t0: str | None = None,
        t1: str | None = None,
        max_age_s: float | None = 60,
    ) -> Metrics:
        """source=epoch: training_log.csv rows. source=progress: remote `history` (columns -> fields),
        merged with cached progress events newer than its last bucket; cached-only and stale when offline."""
        snap = await self.get_run(run_id, max_age_s=max_age_s)
        if source == "epoch":
            cols, rows = self.cache_().csv(run_id)
            if columns:
                idx = [cols.index(c) for c in columns if c in cols]
                cols = [cols[i] for i in idx]
                rows = [[r[i] if i < len(r) else None for i in idx] for r in rows]
            return Metrics(run_id=run_id, source="epoch", columns=cols, rows=rows, as_of=snap.as_of, stale=snap.stale)
        fields = list(columns or DEFAULT_HISTORY_FIELDS)
        h = self._run_host(run_id)
        key = f"history:{run_id}:{','.join(fields)}:{buckets}:{t0}:{t1}"
        stale = snap.stale
        try:
            hist = await self._remote(h).history(run_id, fields, buckets=buckets, t0=t0, t1=t1)
            self.cache_().kv_set(key, hist)
        except ServiceError as e:
            if e.code not in OFFLINE_CODES:
                raise
            self._offline(h, e)
            stale = True
            hist = self.cache_().kv_get(key) or {"t": [], "fields": {f: {"min": [], "mean": [], "max": []}
                                                                    for f in fields}}  # fmt: skip
        t = [parse_ts(x) for x in hist.get("t") or []]
        fdata = {f: {k: list((hist.get("fields") or {}).get(f, {}).get(k) or []) for k in ("min", "mean", "max")}
                 for f in fields}  # fmt: skip
        # Merge cached progress events newer than the last bucket (they arrive via follow/sync between calls).
        last_t = max((x for x in t if x), default=None)
        t1_dt = parse_ts(t1)
        vars_index = self._vars_index(run_id) if any(f.startswith("vars.") for f in fields) else {}
        for ev in self.cache_().events_of(run_id, ["train.progress", "train.vars"]):
            et = parse_ts(ev.get("ts"))
            if et is None or (last_t is not None and et <= last_t) or (t1_dt is not None and et > t1_dt):
                continue
            if parse_ts(t0) is not None and et < parse_ts(t0):  # type: ignore[operator]
                continue
            vals = {f: _field_value(ev, f, vars_index) for f in fields}
            if all(v is None for v in vals.values()):
                continue
            t.append(et)
            for f, v in vals.items():
                for k in ("min", "mean", "max"):
                    fdata[f][k].append(v)
        return Metrics(run_id=run_id, source="progress", columns=fields, t=[x for x in t if x is not None],
                       fields=fdata, as_of=snap.as_of, stale=stale)  # fmt: skip

    def _vars_index(self, run_id: str) -> dict[str, dict[str, int]]:
        """Per event file: column -> index from the latest metrics.schema in that file (A1.19)."""
        out: dict[str, dict[str, int]] = {}
        for ev in self.cache_().events_of(run_id, ["metrics.schema"]):
            cols = (ev.get("data") or {}).get("columns") or []
            out[ev.get("file") or ""] = {c: i for i, c in enumerate(cols)}
        return out

    async def list_outputs(self, run_id: str, max_age_s: float | None = 300) -> Outputs:
        """Checkpoints and forecast files (remote `outputs`), cached for ``max_age_s`` (None: always ask);
        offline, the cached listing comes back with ``stale=True``."""
        h = self._run_host(run_id)
        key = f"outputs:{run_id}"
        cached, at = self.cache_().kv_get_with_time(key)
        if cached is not None and max_age_s is not None and at and time.time() - at <= max_age_s:
            return Outputs.model_validate({**cached, "run_id": run_id})
        try:
            res = await self._remote(h).call("outputs", {"run_id": run_id})
            res["as_of"] = iso(self.clock())
            self.cache_().kv_set(key, res)
            stale = False
        except ServiceError as e:
            if cached is None or not self._degrade(h, e):
                raise
            res, stale = cached, True
        return Outputs(
            run_id=run_id,
            checkpoints=[OutputFile.model_validate(x) for x in res.get("checkpoints") or []],
            forecast_dir=res.get("forecast_dir"),
            files=[OutputFile.model_validate(x) for x in res.get("files") or []],
            truncated=bool(res.get("truncated")),
            as_of=parse_ts(res.get("as_of")),
            stale=stale,
        )

    async def get_logs(
        self, run_id: str, job_key: str | None = None, tail_bytes: int = 65536, grep: str | None = None
    ) -> Logs:
        h = self._run_host(run_id)
        try:
            res = await self._remote(h).logs(run_id, job_key=job_key, tail_bytes=tail_bytes, grep=grep)
            off = res.get("offset")
            return Logs(run_id=run_id, job_key=res.get("job_key"), path=res.get("path"), text=res.get("text") or "",
                        current_frame=res.get("current_frame"), as_of=self.clock(),
                        offset=int(off) if isinstance(off, int) and not grep else None)  # fmt: skip
        except ServiceError as e:
            if not self._degrade(h, e):
                raise
        tails = self.cache_().log_tails(run_id)
        if not tails:
            return Logs(run_id=run_id, job_key=job_key, path=None, text="", current_frame=None, stale=True)
        jk = job_key if job_key in tails else (list(tails)[-1] if job_key is None else None)
        if jk is None:
            return Logs(run_id=run_id, job_key=job_key, path=None, text="", current_frame=None, stale=True)
        t = tails[jk]
        text = (t.get("text") or "")[-tail_bytes:]
        if grep:
            rx = re.compile(grep)
            text = "".join(line + "\n" for line in text.splitlines() if rx.search(line))
        off = t.get("offset")
        return Logs(run_id=run_id, job_key=jk, path=t.get("path"), text=text, current_frame=t.get("current_frame"),
                    as_of=parse_ts(t.get("updated_at")), stale=True,
                    offset=int(off) if isinstance(off, int) and not grep else None)  # fmt: skip

    async def diagnose_run(self, run_id: str) -> Diagnosis:
        snap = await self.get_run(run_id, max_age_s=60)
        h = self._run_host(run_id)
        remote: dict[str, Any] | None = None
        log_text: str | None = None
        try:
            remote = await self._remote(h).call("diagnose", {"run_id": run_id, "job_key": None})
        except ServiceError as e:
            if not self._degrade(h, e) and e.code not in ("unsupported", "bad_request", "not_found"):
                raise
        if remote is None:
            with contextlib.suppress(ServiceError):
                logs = await self.get_logs(run_id, tail_bytes=65536)
                log_text = logs.text
        cols, rows = self.cache_().csv(run_id)
        diag = diagnose(snap, remote, log_text, [dict(zip(cols, r)) for r in rows])
        return diag

    async def list_files(self, path: str, pattern: str = "*", host: str | None = None) -> Listing:
        h = self._host(host)
        res = await self._remote(h).ls(path, pattern=pattern)
        return Listing(host=h, path=str(res.get("path") or path),
                       entries=[FileEntry.model_validate(e) for e in res.get("entries") or []],
                       truncated=bool(res.get("truncated")))  # fmt: skip

    async def read_file(
        self, path: str, offset: int = 0, length: int = 1048576, host: str | None = None
    ) -> dict[str, Any]:
        """The remote `read` result (scoped by credit.remote's allowed roots)."""
        h = self._host(host)
        return await self._remote(h).read(path, offset=offset, length=length)

    async def render_fields(self, run_id: str, fields: list[str], **kwargs: Any) -> dict[str, Any]:
        """Remote `render`; returns {files: [...], images: [{path, mime, base64}]}. May raise unsupported."""
        h = self._run_host(run_id)
        row = self._run_row(run_id)
        run_dir = (row.get("ledger") or {}).get("run_dir")
        config = kwargs.pop("config", None) or (f"{run_dir}/config.yml" if run_dir else (row.get("run_json") or {}).get("config"))
        res = await self._remote(h).render(config=config, fields=list(fields), **kwargs)
        images = []
        for p in res.get("files") or []:
            try:
                r = await self._remote(h).read(p, length=16 * 1048576, encoding="base64")
            except ServiceError:
                continue
            data = r.get("data") or ""
            if r.get("encoding") != "base64":
                data = base64.b64encode(data.encode()).decode()
            images.append({"path": p, "mime": "image/png", "base64": data})
        return {"files": list(res.get("files") or []), "images": images}

    # =====================================================================
    # waiting and live events
    # =====================================================================
    async def wait_for_run(
        self,
        run_id: str,
        until: WaitUntil = "state_change",
        timeout_s: float = 300,
        after: int | None = None,
        progress: ProgressCallback | None = None,
    ) -> WaitResult:
        snap = await self.get_run(run_id, max_age_s=self.wait_sync_every_s)
        start_state = snap.state
        cursor = self.cache_().max_seq() if after is None else after
        first = cursor
        t_start = time.monotonic()
        last_sync = time.monotonic()
        last_progress = 0.0
        reason: str = "timeout"
        self._acquire([run_id])
        try:
            while True:
                evs = self.cache_().events_after(cursor, [run_id], None, 1000)
                if evs:
                    cursor = evs[-1]["seq"]
                    if _matches(until, evs, start_state):
                        reason = "matched"
                        break
                snap = self._snapshot(run_id, stale=self._host_failing(snap.host))
                if until == "state_change" and snap.state != start_state:
                    reason = "matched"
                    break
                if snap.state in FINAL_STATES:
                    # Already finished when called with until=finished: that is the match. Otherwise the run ended
                    # before the awaited event happened.
                    reason = "matched" if until == "finished" else "finished"
                    if until in ("state_change", "any", "epoch", "checkpoint") and snap.state == start_state:
                        reason = "finished"
                    break
                elapsed = time.monotonic() - t_start
                if elapsed >= timeout_s:
                    reason = "timeout"
                    break
                if progress is not None and time.monotonic() - last_progress >= 5:
                    last_progress = time.monotonic()
                    with contextlib.suppress(Exception):
                        await progress(elapsed, timeout_s, snap.detail)
                ch = self.channels.get(snap.host)
                followed = ch is not None and run_id in ch.active and ch.status == "connected"
                if not followed and time.monotonic() - last_sync >= self.wait_sync_every_s:
                    last_sync = time.monotonic()
                    await self._refresh_runs(self._run_host(run_id), [run_id])
                    continue
                await self.notifier.wait(min(POLL_S, max(0.01, timeout_s - elapsed)))
        finally:
            self._release([run_id])
        snap = self._snapshot(run_id, stale=self._host_failing(snap.host))
        evs = self.cache_().events_after(first, [run_id], None, 200)
        out = [self._local_event(e) for e in evs]
        return WaitResult(run_id=run_id, reason=reason, snapshot=snap, events=out,  # type: ignore[arg-type]
                          next_after=out[-1].seq if out else first)  # fmt: skip

    def subscribe(
        self, run_ids: list[str] | None = None, types: list[str] | None = None, after: int | None = None
    ) -> AsyncIterator[LocalEvent]:
        """Replay cached events with seq > after (when given), then yield new ones as they arrive.

        Opening a subscription for a running run makes sure its follow channel is open; the
        channel closes when no subscriber or open-app consumer needs it."""
        return self._subscribe(run_ids, types, after)

    async def _subscribe(
        self, run_ids: list[str] | None, types: list[str] | None, after: int | None
    ) -> AsyncIterator[LocalEvent]:
        cache = self.cache_()
        last = cache.max_seq() if after is None else int(after)
        # A2.3: only explicit run_ids keep follow channels open; an all-runs subscription never opens one.
        keys = list(run_ids) if run_ids else []
        if keys:
            self._acquire(keys)
        try:
            while True:
                evs = cache.events_after(last, run_ids, types, 500)
                for e in evs:
                    last = e["seq"]
                    yield self._local_event(e)
                if len(evs) >= 500:
                    continue
                if not self._started:
                    return
                await self.notifier.wait(POLL_S)
        finally:
            if self._started and keys:
                self._release(keys)

    @contextlib.asynccontextmanager
    async def hold_follow(self, run_ids: list[str] | None = None) -> AsyncIterator[None]:
        """Keep follow channels open for these runs (None: every running run — the "app is open" consumer)."""
        keys = list(run_ids) if run_ids else [ALL]
        self._acquire(keys)
        try:
            yield
        finally:
            if self._started:
                self._release(keys)

    # ---- follow membership ---------------------------------------------------
    def _acquire(self, keys: list[str]) -> None:
        for k in keys:
            self._consumers[k] = self._consumers.get(k, 0) + 1
        self._update_follow()

    def _release(self, keys: list[str]) -> None:
        for k in keys:
            n = self._consumers.get(k, 0) - 1
            if n <= 0:
                self._consumers.pop(k, None)
            else:
                self._consumers[k] = n
        self._update_follow()

    def _desired_by_host(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {h: set() for h in self.transports}
        if not self._consumers or self.cache is None:
            return out
        cache = self.cache_()
        if ALL in self._consumers:
            rows = cache.run_rows()
        else:
            rows = [r for r in (cache.run_row(k) for k in self._consumers) if r is not None]
        for r in rows:
            if r.get("removed") or r.get("state") != "running":
                continue
            h = r["host"] if r["host"] in self.transports else None
            if h is None:
                with contextlib.suppress(ServiceError):
                    h = self._run_host(r["run_id"])
            if h:
                out.setdefault(h, set()).add(r["run_id"])
        return out

    def _update_follow(self) -> None:
        if not self._started or not self.is_owner:
            return
        for host, ids in self._desired_by_host().items():
            ch = self.channels.get(host)
            if ch is None:
                if not ids:
                    continue
                ch = FollowChannel(host, self._remote(host), self.engine_(), interval_s=self.follow_interval_s,
                                   **self.follow_kwargs)  # fmt: skip
                self.channels[host] = ch
            ch.set_runs(ids)

    def _schedule_sync(self, key: str, run_id: str, delay_s: float) -> None:
        if key in self._pending_syncs or not self._started:
            return

        async def later() -> None:
            try:
                await asyncio.sleep(delay_s)
            finally:
                self._pending_syncs.pop(key, None)  # before syncing, so that sync may schedule the next one
            with contextlib.suppress(ServiceError):
                await self.engine_().sync(self._run_host(run_id), run_ids=[run_id])

        t = asyncio.create_task(later())
        self._pending_syncs[key] = t
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _on_terminal_event(self, run_id: str, typ: str) -> None:
        """A follow frame carried an exit/stop marker: fetch scheduler state soon (debounced)."""
        self._schedule_sync(f"term:{run_id}", run_id, 2.0)

    def _on_csv_pending(self, run_id: str) -> None:
        """A5.4: the CSV was withheld (still settling); resync ~3 s later, even for a terminal run.

        Gives up after 5 minutes of continuous pending (a CSV whose last line never gets terminated).
        """
        first = self._csv_pending_since.setdefault(run_id, time.monotonic())
        if time.monotonic() - first > 300:
            return
        self._schedule_sync(f"csv:{run_id}", run_id, self.csv_pending_resync_s)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


CSV_PENDING_RESYNC_S = 3.0
SUBMIT_BASE_TIMEOUT_S = 60.0
SUBMIT_PER_JOB_TIMEOUT_S = 130.0  # each qsub/sbatch may take up to 120 s (A5.5)


def _entry(row: dict[str, Any]) -> ActivityEntry:
    return ActivityEntry.model_validate({**row, "at": datetime.fromtimestamp(row["at"], tz=timezone.utc)})


def _jsonable(obj: Any) -> Any:
    """Pydantic models and plain containers, as JSON-ready data (for the approvals table)."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def _matches(until: str, evs: list[dict[str, Any]], start_state: str) -> bool:
    for e in evs:
        t = e["type"]
        if until == "any" and t not in ("log.frame", "sync.completed", "connection.changed"):
            return True
        if until == "epoch" and t == "train.epoch":
            return True
        if until == "checkpoint" and t == "checkpoint.saved":
            return True
        if until in ("state_change", "finished") and t == "run.updated":
            st = (e.get("data") or {}).get("state")
            if until == "state_change" and st and st != start_state:
                return True
            if until == "finished" and st in FINAL_STATES:
                return True
    return False


def _field_value(ev: dict[str, Any], field: str, vars_index: dict[str, dict[str, int]]) -> float | None:
    data = ev.get("data") or {}
    if field.startswith("vars."):
        if ev.get("type") != "train.vars":
            return None
        idx = vars_index.get(ev.get("file") or "", {}).get(field[5:])
        vals = data.get("values") or []
        v = vals[idx] if idx is not None and idx < len(vals) else None
    else:
        if ev.get("type") != "train.progress":
            return None
        v: Any = data
        for k in field.split("."):
            v = v.get(k) if isinstance(v, dict) else None
        if isinstance(v, dict):
            v = v.get("mean")
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        with contextlib.suppress(ValueError):
            return float(v)
    return None


__all__ = ["Service", "HostProfile", "datetime"]
