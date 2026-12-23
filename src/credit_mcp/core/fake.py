"""An in-process HPC for tests and demos that runs the REAL ``credit.remote`` verbs (cmd/miles-credit).

``FakeHPC`` owns a directory tree laid out exactly as on HPC (remote-protocol.md "On-disk layout"): a ``CREDIT_HOME``
ledger, run directories with ``run.json`` / ``events/*.jsonl`` / scripts written by ``credit.runs``, scheduler logs
and ``training_log.csv``, and a ``remote.yaml`` policy. Each verb is ``credit.remote.VERBS[verb](request)`` run
in-process; what is fake is only the world around it: the scheduler (``qsub``/``sbatch``/``qstat``/``sacct``/``qdel``
stand-ins), the clock, the host's identity, and a few heavy verbs that need torch (see ``FAKED_VERBS``).
``FakeTransport`` plugs it into core as a host::

    hpc = FakeHPC(tmp_path / "hpc")
    svc = Service(home=tmp_path / "home", transports={"fake": FakeTransport("fake", hpc)}, auto_sync=False)
    await svc.start()
    run_id = hpc.create_run(jobs=2, epochs_total=4, epochs_per_job=2)
    hpc.start_job(run_id, 1); hpc.train_epoch(run_id, 1, epoch=0)
    snap = await svc.get_run(run_id, max_age_s=0)

Test knobs: ``online``, ``needs_login``, ``fail[verb] = (code, message[, data])``, ``policy`` (``remote.yaml``
``budgets``/``redact``/``audit``, plus ``used_gpu_hours_24h`` to seed the GPU-hour ledger), ``roots`` (the policy's
served folders), ``verbs`` (the verb table; patch an entry to wrap a real verb), ``latency_s[verb]``, ``calls`` (verb
log), ``csv_settle_s``, ``max_bytes_default``, ``ping_s``, ``drop_streams()``, ``stall_streams()``.

Needs a miles-credit checkout at ``../miles-credit`` (next to credit-mcp) or ``credit`` installed; see
:func:`miles_credit`.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import getpass
import io
import json
import os
import sys
import threading
import time as _time
import traceback
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from ..models import ConnectionStatus
from .settings import HostProfile
from .timeutil import iso, parse_ts
from .transport import Stream, Transport, TransportError

FINAL_JOB = {"finished", "gone"}
MILES_CREDIT_ENV = "CREDIT_MILES_CREDIT"  # a miles-credit checkout to use instead of ../miles-credit

# ---------------------------------------------------------------------------------------------------------------
# miles-credit: where the real credit.remote comes from
# ---------------------------------------------------------------------------------------------------------------


def miles_credit_checkout() -> Path:
    """The miles-credit checkout the fake falls back to: ``$CREDIT_MILES_CREDIT``, else ``../miles-credit``."""
    env = os.environ.get(MILES_CREDIT_ENV)
    return Path(env) if env else Path(__file__).resolve().parents[4] / "miles-credit"


_MC: types.SimpleNamespace | None = None


def miles_credit() -> types.SimpleNamespace:
    """Import the real ``credit.remote`` (and the ``credit.runs`` / ``credit.cli._submit`` it drives), once.

    An importable ``credit`` (installed miles-credit) wins; otherwise the checkout from
    :func:`miles_credit_checkout` goes on ``sys.path``. Raises ``ImportError`` saying how to fix it.
    """
    global _MC
    if _MC is not None:
        return _MC
    try:
        import credit.remote  # noqa: F401
    except ImportError:
        repo = miles_credit_checkout()
        if not (repo / "credit" / "remote" / "__init__.py").is_file():
            raise ImportError(
                f"credit_mcp.core.fake runs the real credit.remote verbs, but miles-credit was not found: install it "
                f"(pip install -e <miles-credit> --no-deps) or check it out at {repo} (or set ${MILES_CREDIT_ENV})"
            ) from None
        sys.path.insert(0, str(repo))
        import credit.remote  # noqa: F401
    import importlib

    from credit import runs
    from credit.remote import _delta, _guard, _sched

    remote = sys.modules["credit.remote"]
    submit = importlib.import_module("credit.cli._submit")  # by module path: credit.cli._submit is also a function
    _MC = types.SimpleNamespace(remote=remote, runs=runs, delta=_delta, guard=_guard, sched=_sched, submit=submit)
    return _MC


# ---------------------------------------------------------------------------------------------------------------
# The world around the verbs: clock, identity
# ---------------------------------------------------------------------------------------------------------------


class FakeClock:
    def __init__(self, start: datetime | None = None):
        self.t = start or datetime(2026, 10, 30, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> datetime:
        self.t = self.t + timedelta(seconds=seconds)
        return self.t


class _ClockTime:
    """The ``time`` module with ``time()`` read from a FakeClock (patched into ``credit.runs`` / ``_guard``)."""

    def __init__(self, clock: Callable[[], datetime]):
        self._clock = clock

    def time(self) -> float:
        return self._clock().timestamp()

    def __getattr__(self, name: str) -> Any:
        return getattr(_time, name)


class _Host:
    """The ``socket`` module with this host's name."""

    def __init__(self, hostname: str):
        self._hostname = hostname

    def gethostname(self) -> str:
        return self._hostname

    def __getattr__(self, name: str) -> Any:
        import socket

        return getattr(socket, name)


# One verb at a time across every FakeHPC in the process: credit.remote reads os.environ and module state.
_LOCK = threading.RLock()

# Verbs whose real implementation needs torch (credit.remote answers `needs_dependency` without it), faked here.
FAKED_VERBS = ("check", "components", "build_config")


class FakeHPC:
    def __init__(self, root: str | os.PathLike, clock: Any = None, user: str = "fakeuser", hostname: str = "fakehost"):
        miles_credit()
        self.root = Path(root)
        self.clock = clock or FakeClock()
        self.user = user
        self.hostname = hostname
        self.credit_version: str | None = None  # None: whatever the miles-credit install reports
        self.credit_home = self.root / "credit_home"  # $CREDIT_HOME
        self.home = self.root / "home"  # the served folder (the policy's root), like /glade/work/$USER
        self.owner_home = self.root / "owner"  # the account's real home: ~/.credit/budget.jsonl
        self.bin = self.root / "bin"  # $CREDIT_PBS_BIN: inert stubs, so hello sees a scheduler
        self.repo_root = self.root / "repo"  # what hello reports and examples/docs read
        for d in (self.credit_home / "runs", self.home, self.owner_home, self.bin):
            d.mkdir(parents=True, exist_ok=True)
        self.ledger = self.credit_home / "runs" / "index.jsonl"
        self.ledger.touch()
        self._seed_repo()
        self.schedulers = {"pbs"}
        self.roots: list[Path] | None = [self.home]
        self.policy: dict[str, Any] | None = None
        self.target_defaults: dict[str, Any] = {
            "cluster": "derecho", "server": "desched1", "queue": "main", "account": "NAML0001", "nodes": 1, "gpus": 4,
            "cpus": 64, "mem": "480GB"}  # fmt: skip
        self.jobs: dict[str, dict[str, Any]] = {}
        self.online = True
        self.needs_login = False
        self.fail: dict[str, tuple[Any, ...]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.latency_s: dict[str, float] = {}
        self.csv_settle_s = 0.0
        self.max_bytes_default = 4 * 1024 * 1024
        self.ping_s = 15.0
        self.streams: list[FakeStream] = []
        self._next_job = 5000
        self._records: dict[str, Any] = {}  # this host's credit.remote._delta._RECORDS
        mc = miles_credit()
        self.verbs: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            **mc.remote.VERBS, "check": self._fake_check, "components": self._fake_components,
            "build_config": self._fake_build_config}  # fmt: skip

    def _seed_repo(self) -> None:
        ex = self.repo_root / "config" / "gen_2" / "examples"
        docs = self.repo_root / "docs" / "source"
        for d in (ex, docs):
            d.mkdir(parents=True, exist_ok=True)
        (ex / "smoke.yml").write_text("# smoke example\ntrainer:\n  epochs: 2  # total\n  num_epoch: 1\n")
        (docs / "quickstart.md").write_text("# Quickstart\n")
        (docs / "training.md").write_text("# Training\n")

    # ------------------------------------------------------------------ scope
    @contextlib.contextmanager
    def scope(self):
        """Make the process look like this host for credit.remote: env, policy file, clock, identity, scheduler.

        Holds a process-wide lock, so two FakeHPCs (or threads) never interleave; re-entrant."""
        mc = miles_credit()
        with _LOCK:
            env = {"CREDIT_HOME": str(self.credit_home), "CREDIT_PBS_BIN": str(self.bin),
                   "CREDIT_SLURM_BIN": str(self.bin),
                   "CREDIT_REMOTE_ALLOW": None if self.roots is None else ":".join(map(str, self.roots)),
                   # CREDIT has no built-in PBS account any more; a login shell on HPC usually exports one.
                   "PBS_ACCOUNT": self.target_defaults.get("account")}  # fmt: skip
            saved_env = {k: os.environ.get(k) for k in env}
            clock, host = _ClockTime(self.clock), _Host(self.hostname)
            patches = [
                (mc.runs, "time", clock), (mc.guard, "time", clock), (mc.runs, "socket", host),
                (mc.remote, "socket", host), (getpass, "getuser", lambda: self.user),
                (mc.guard, "owner_home", lambda: str(self.owner_home)), (mc.guard, "_REDACTS", None),
                (mc.delta, "_RECORDS", self._records), (mc.delta, "CSV_SETTLE_S", self.csv_settle_s),
                (mc.remote, "_repo_root", lambda: str(self.repo_root)),
                (mc.submit, "_repo_root", lambda: str(self.repo_root)),
                (mc.sched, "query", self._sched_query), (mc.sched, "cancel_job", self._sched_cancel),
                (mc.runs, "submit_job", self._sched_submit), (mc.submit, "submit_job", self._sched_submit),
            ]  # fmt: skip
            if self.credit_version is not None:
                patches.append((mc.runs, "credit_version", lambda: self.credit_version))
            saved = [(obj, name, getattr(obj, name)) for obj, name, _ in patches]
            try:
                for k, v in env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                for obj, name, value in patches:
                    setattr(obj, name, value)
                self._write_policy(mc)
                self._write_stubs()
                yield mc
            finally:
                for obj, name, value in reversed(saved):
                    setattr(obj, name, value)
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    _STUBS = {"pbs": ("qsub", "qstat", "qdel"), "slurm": ("sbatch", "sacct", "squeue", "scancel")}

    def _write_stubs(self) -> None:
        """Scheduler tools for ``hello.schedulers`` to find; never run (``_sched``/``submit_job`` are patched)."""
        for sched, tools in self._STUBS.items():
            for tool in tools:
                p = self.bin / tool
                if sched in self.schedulers and not p.exists():
                    p.write_text(f"#!/bin/sh\necho 'FakeHPC: {tool} is not patched' >&2\nexit 1\n")
                    p.chmod(0o755)
                elif sched not in self.schedulers:
                    p.unlink(missing_ok=True)

    def _write_policy(self, mc: types.SimpleNamespace) -> None:
        pol = dict(self.policy or {})
        used = pol.pop("used_gpu_hours_24h", None)
        if self.roots is not None:
            pol["roots"] = [str(r) for r in self.roots]
        p = self.credit_home / "remote.yaml"
        text = yaml.safe_dump(pol, sort_keys=False) if pol else None
        if text is None:
            p.unlink(missing_ok=True)
        elif not p.exists() or p.read_text() != text:
            p.write_text(text)
        if isinstance(used, (int, float)):  # GPU-hours of earlier submits, in the budget ledger
            lines = mc.runs.read_lines(mc.guard.budget_path())[0]
            seeded = sum(ln.get("gpu_hours") or 0 for _, _, ln in lines if ln.get("run_id") == "earlier-submits")
            if abs(used - seeded) > 1e-9:
                mc.guard.record_gpu_hours("earlier-submits", used - seeded)

    # ------------------------------------------------------------------ protocol
    async def handle(self, verb: str, request: dict[str, Any] | None) -> dict[str, Any]:
        request = request or {}
        self.calls.append((verb, request))
        if self.latency_s.get(verb):
            await asyncio.sleep(self.latency_s[verb])
        if verb in self.fail:
            code, msg, data = (*self.fail[verb], None)[:3]
            return {"ok": False, "protocol": 1, "error": {"code": code, "message": msg, "fix": None, "data": data}}
        return self.respond(verb, request)

    def respond(self, verb: str, request: dict[str, Any]) -> dict[str, Any]:
        """One ``credit.remote <verb>`` call: the response envelope, as ``credit.remote.main`` writes it."""
        with self.scope() as mc:
            r, runs = mc.remote, mc.runs
            req = json.loads(json.dumps(request))  # what the verb gets over the wire
            if verb == "sync" and not req.get("max_bytes"):  # sync's 4 MiB page, smaller to exercise `more` paging
                req["max_bytes"] = self.max_bytes_default
            tee = r._TeeStderr(sys.stderr)
            try:
                if verb not in self.verbs:
                    raise r.RemoteError("bad_request", f"unknown verb {verb!r}; expected one of "
                                                       f"{', '.join(sorted(self.verbs))}, follow")  # fmt: skip
                with contextlib.redirect_stderr(tee):
                    result = self.verbs[verb](req)
                response = {"ok": True, "protocol": r.PROTOCOL, "result": result}
            except r.RemoteError as exc:
                response = r._error(exc.code, exc.message, exc.fix, exc.data)
            except runs.PathScopeError as exc:
                fix = None if runs.policy_configured() else (
                    f"No folders are set up for credit-mcp on this host yet. In a shell on it, run `{r.SETUP_COMMAND}`.")
                response = r._error("forbidden_path", str(exc), fix)
            except runs.SchedulerError as exc:
                response = r._error("scheduler_error", str(exc))
            except SystemExit as exc:
                response = r._error("config_error", tee.buf.strip()[-1000:] or f"exited with status {exc.code}")
            except Exception as exc:  # noqa: BLE001 - as credit.remote.main
                frames = "".join(traceback.format_list(traceback.extract_tb(exc.__traceback__)[-3:]))
                response = r._error("internal", f"{type(exc).__name__}: {str(exc)[:1000]}\n{frames}")
            mc.guard.audit(verb, req, response)
            return json.loads(json.dumps(runs.jsonable(response), allow_nan=False))

    def verb(self, verb: str, request: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a verb directly (no fail/latency knobs, not logged in ``calls``): its result, or raise
        ``credit.remote.RemoteError``."""
        res = self.respond(verb, request or {})
        if not res["ok"]:
            e = res["error"]
            raise miles_credit().remote.RemoteError(e["code"], e["message"], e.get("fix"), e.get("data"))
        return res["result"]

    # ---- the verbs credit.remote can't run without torch (needs_dependency), faked: FAKED_VERBS
    def _fake_check(self, req: dict[str, Any]) -> dict[str, Any]:
        """FAKE (credit check needs torch): a YAML parse and a missing-trainer warning, in check's report shape."""
        mc = miles_credit()
        text = req.get("yaml")
        if text is None:
            path = mc.runs.resolve_in_scope(mc.remote._require(req, "config"))
            mc.remote._request_config(path)
            text = Path(path).read_text()
        findings = []
        try:
            conf = yaml.safe_load(text or "") or {}
            if "trainer" not in conf:
                findings.append({"severity": "warning", "where": "trainer", "message": "no trainer block", "fix": None})
        except yaml.YAMLError as e:
            findings.append({"severity": "error", "where": "yaml", "message": str(e), "fix": None})
        return {"report": {"config": req.get("config"), "errors": sum(f["severity"] == "error" for f in findings),
                           "warnings": sum(f["severity"] == "warning" for f in findings), "findings": findings},
                "derived": {"n_jobs": 1}}  # fmt: skip

    def _fake_components(self, req: dict[str, Any]) -> dict[str, Any]:
        """FAKE (the registries import torch): a fixed catalogue in components' shapes."""
        kinds = {"models": ["fuxi", "wxformer"], "trainers": ["era5-gen2"], "datasets": ["era5"], "preblocks": [],
                 "postblocks": [], "losses": ["mse"], "metrics": ["rmse"]}  # fmt: skip
        if req.get("key"):
            return {"kind": req.get("kind"), "key": req["key"], "class": "Fake", "module": "credit.fake", "doc": "",
                    "params": [{"name": "dim", "default": 64, "annotation": "int", "required": False}]}  # fmt: skip
        if req.get("kind"):
            return {"kinds": {req["kind"]: kinds.get(req["kind"], [])}}
        return {"kinds": kinds}

    def _fake_build_config(self, req: dict[str, Any]) -> dict[str, Any]:
        """FAKE (credit begin's builder imports the model code, so torch): the state dumped as YAML, with the real
        verb's argument checks and result shape."""
        state = req.get("state")
        r = miles_credit().remote
        if not isinstance(state, dict):
            raise r.RemoteError("bad_request", "'state' (a credit begin state dict) is required")
        if req.get("write"):
            raise r.RemoteError("bad_request", "build_config only returns the yaml; save it with the write verb")
        return {"yaml": yaml.safe_dump(state, sort_keys=False)}

    # ------------------------------------------------------------------ the fake scheduler
    def _sched_submit(self, scheduler: str, script_path: str, depend_on: str | None = None,
                      log_dir: str | None = None, job_name: str | None = None,
                      env: dict[str, str] | None = None) -> str:  # fmt: skip
        """``credit.runs.submit_job``: qsub / sbatch / the local launcher. The job queues (held behind ``depend_on``)."""
        run_dir = os.path.dirname(os.path.dirname(script_path))
        try:
            target = miles_credit().runs.read_run(run_dir).get("target") or {}
        except (OSError, ValueError):
            target = {}
        self._next_job += 1
        n = str(self._next_job)
        job_id = {"pbs": f"{n}.{target.get('server') or 'desched1'}", "slurm": n}.get(scheduler, f"local-{n}")
        self.jobs[job_id] = {
            "state": "held" if depend_on else "queued", "raw_state": "H" if depend_on else "Q", "exit_status": None,
            "exec_host": None, "estimated_start": None, "walltime_used": None,
            "walltime_limit": target.get("walltime"), "comment": None, "hold_types": "s" if depend_on else None,
            "run_id": (env or {}).get("CREDIT_RUN_ID"), "job_name": job_name}  # fmt: skip
        return job_id

    def _sched_query(self, jobs: list) -> tuple:
        """``credit.remote._sched.query``: ``({job_id: JobState}, {})`` from ``self.jobs``."""
        state = miles_credit().sched._state
        out = {}
        for _, jid, _ in jobs:
            js = self.jobs.get(jid)
            out[jid] = state("gone") if js is None else state(**{k: v for k, v in js.items()
                                                                  if k not in ("run_id", "job_name")})  # fmt: skip
        return out, {}

    def _sched_cancel(self, scheduler: str, job_id: str, run_dir: str | None = None) -> None:
        """``credit.remote._sched.cancel_job``: qdel / scancel / TERM. A running job's TERM trap writes job.signaled."""
        js = self.jobs.get(job_id)
        if js is None or js["state"] in FINAL_JOB:
            raise miles_credit().runs.SchedulerError(f"qdel: Unknown Job Id {job_id}")
        if js["state"] == "running" and run_dir:
            jk = miles_credit().runs.job_key(job_id)
            self._append_event(Path(run_dir), f"{jk}.script.jsonl", "job.signaled", {"signal": "TERM"}, "script", jk,
                               host=js.get("exec_host"))  # fmt: skip
            js.update(state="finished", raw_state="F", exit_status=271)
        else:
            js.update(state="gone", raw_state=None)

    # ------------------------------------------------------------------ helpers
    def now(self) -> str:
        return iso(self.clock())  # type: ignore[return-value]

    def run_dirs(self) -> dict[str, Path]:
        with self.scope() as mc:
            return {rid: Path(e["run_dir"]) for rid, e in mc.runs.ledger_index().items()}

    def run_dir(self, run_id: str) -> Path:
        d = self.run_dirs().get(run_id)
        if d is None:
            raise KeyError(f"unknown run {run_id}")
        return d

    def run_json(self, run_id: str) -> dict[str, Any]:
        """``run.json`` with its jobs merged from ``submit.jsonl`` (``credit.runs.load_run``)."""
        return miles_credit().runs.load_run(str(self.run_dir(run_id)))

    def write_run_json(self, run_id: str, rj: dict[str, Any]) -> None:
        miles_credit().runs.write_run(str(self.run_dir(run_id)), rj)

    def _append_event(self, run_dir: Path, fname: str, typ: str, data: dict[str, Any] | None, writer: str,
                      job: str | None, ts: str | None = None, host: str | None = None) -> None:  # fmt: skip
        with self.scope() as mc:
            ev = mc.runs.make_event(typ, data, writer, job=job, rank=0 if writer == "proc" else None)
            if ts:
                ev["ts"] = ts
            if host:
                ev["src"]["host"] = host
            mc.runs.append_event(str(run_dir), fname, ev)

    def emit(self, run_id: str, job_key: str | None, writer: str, typ: str, data: dict[str, Any] | None = None,
             ts: str | None = None, host: str | None = None) -> None:  # fmt: skip
        """Append an event as its one writer would: ``submit.jsonl``, or ``<job_key>.<script|proc>.jsonl``."""
        if writer == "submit":
            self._append_event(self.run_dir(run_id), "submit.jsonl", typ, data, writer, None, ts, host)
        else:
            self._append_event(self.run_dir(run_id), f"{job_key}.{writer}.jsonl", typ, data, writer, job_key, ts,
                               host or "dec0001")  # fmt: skip

    def write_partial(self, run_id: str, job_key: str, writer: str, text: str) -> None:
        """Append bytes without a newline (a writer mid-line)."""
        p = self.run_dir(run_id) / "events" / f"{job_key}.{writer}.jsonl"
        with open(p, "a") as f:
            f.write(text)

    def job_of(self, run_id: str, index: int) -> dict[str, Any]:
        for j in self.run_json(run_id)["jobs"]:
            if j["index"] == index:
                return j
        raise KeyError(index)

    def delta(self, run_id: str, cursor: dict[str, Any] | None, progress: str = "all", log_tail_bytes: int = 65536,
              max_bytes: int = 4 * 1024 * 1024) -> dict[str, Any]:  # fmt: skip
        """The RunDelta ``sync`` would return for this run (``credit.remote._delta.run_delta``)."""
        with self.scope() as mc:
            delta, _ = mc.delta.run_delta(mc.runs.find_run(run_id), cursor, progress, log_tail_bytes, [max_bytes])
            return json.loads(json.dumps(mc.runs.jsonable(delta)))

    # ------------------------------------------------------------------ scenario API
    def write_config(self, path: str | os.PathLike, epochs: int | None = 4, num_epoch: int | None = 2,
                     save_loc: str | os.PathLike | None = None, walltime: str = "01:00:00", extra: str = "") -> Path:
        """A config the real ``plan`` accepts: ``save_loc`` and a ``pbs:`` block with a conda env and a walltime
        (4 GPUs x 1 h = 4 GPU-hours per job on derecho)."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        trainer = "".join(f"  {k}: {v}\n" for k, v in (("epochs", epochs), ("num_epoch", num_epoch)) if v is not None)
        p.write_text(f"save_loc: {save_loc or p.parent}\ntrainer:\n{trainer}pbs:\n  conda: credit\n"
                     f"  walltime: '{walltime}'\n{extra}")
        return p

    def create_run(
        self,
        kind: str = "train",
        name: str = "exp",
        jobs: int = 1,
        epochs_total: int | None = 4,
        epochs_per_job: int | None = 2,
        scheduler: str = "pbs",
        created_by: str = "cli",
        walltime: str = "01:00:00",
        save_loc: str | None = None,
        run_id: str | None = None,
        parent_run_id: str | None = None,
        target: dict[str, Any] | None = None,
    ) -> str:
        """A run as ``credit submit`` leaves it (``credit.runs.create_run`` + ``add_job``), its jobs in the queue."""
        with self.scope() as mc:
            run_id = run_id or mc.runs.new_run_id(kind)
            sl = Path(save_loc) if save_loc else self.home / "runs" / run_id
            log_dir = sl / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            cfg = sl / "config.yml"
            if not cfg.exists():
                self.write_config(cfg, epochs_total, epochs_per_job, save_loc=sl, walltime=walltime)
            tgt = {**self.target_defaults, "scheduler": scheduler, "walltime": walltime, "log_dir": str(log_dir),
                   **(target or {})}  # fmt: skip
            train = kind == "train"
            record = mc.runs.create_run(run_id, kind, str(cfg), str(sl), tgt, created_by=created_by, name=name,
                                        epochs_total=epochs_total if train else None,
                                        epochs_per_job=epochs_per_job if train else None,
                                        parent_run_id=parent_run_id)  # fmt: skip
            rd = mc.runs.run_dir_for(str(sl), run_id)
            prev = None
            for i in range(1, jobs + 1):
                rel = mc.runs.write_script(rd, i, "#!/bin/bash\necho fake\n")
                job_id = self._sched_submit(scheduler, os.path.join(rd, rel), depend_on=prev, log_dir=str(log_dir),
                                            job_name=f"{run_id}-{i}", env={"CREDIT_RUN_ID": run_id})  # fmt: skip
                mc.runs.add_job(rd, record, {"index": i, "job_id": job_id, "depends_on": prev, "config": str(cfg),
                                             "script": rel})  # fmt: skip
                prev = job_id
        return run_id

    def set_job(self, run_id: str, index: int, **fields: Any) -> None:
        self.jobs[self.job_of(run_id, index)["job_id"]].update(fields)

    def start_job(self, run_id: str, index: int, host: str = "dec0001", proc: bool = True) -> str:
        j = self.job_of(run_id, index)
        self.jobs[j["job_id"]].update(state="running", raw_state="R", exec_host=host, walltime_used="00:00:00",
                                      hold_types=None)  # fmt: skip
        self.emit(run_id, j["job_key"], "script", "job.started", {"host": host}, host=host)
        if proc:
            self.emit(run_id, j["job_key"], "proc", "process.started",
                      {"pid": 1234, "world_size": 4, "credit_version": "fake", "torch_version": "x", "gpus": 4},
                      host=host)  # fmt: skip
        return j["job_key"]

    def finish_job(self, run_id: str, index: int, code: int = 0, release_next: bool = True) -> None:
        j = self.job_of(run_id, index)
        self.emit(run_id, j["job_key"], "script", "job.exited", {"code": code})
        self.jobs[j["job_id"]].update(state="finished", raw_state="F", exit_status=code)
        for x in [x for x in self.run_json(run_id)["jobs"] if x["index"] > index]:
            js = self.jobs[x["job_id"]]
            if code != 0:
                js.update(state="gone", raw_state=None)  # afterok chain removed (and forgotten)
            elif release_next and x["index"] == index + 1:
                js.update(state="queued", raw_state="Q", hold_types=None)

    def signal_job(self, run_id: str, index: int, signal: str = "TERM", walltime: bool = False) -> None:
        j = self.job_of(run_id, index)
        self.emit(run_id, j["job_key"], "script", "job.signaled", {"signal": signal})
        js = self.jobs[j["job_id"]]
        js.update(state="finished", raw_state="F", exit_status=271)
        if walltime:  # what PBS does: the qstat comment, and its line in the job's output
            js.update(walltime_used=js.get("walltime_limit"), comment="job killed: walltime 3610 exceeded limit 3600")
            self.append_log(run_id, j["job_key"], "=>> PBS: job killed: walltime 3610 exceeded limit 3600\n")
        for x in self.run_json(run_id)["jobs"]:
            if x["index"] > index:
                self.jobs[x["job_id"]].update(state="gone", raw_state=None)

    def log_path(self, run_id: str, job_key: str) -> Path:
        """Where the scheduler writes the job's output (``credit.remote._delta.find_log``'s names)."""
        rj = self.run_json(run_id)
        t = rj["target"]
        d = Path(t["log_dir"])
        if t.get("scheduler") == "local":
            return d / f"{job_key}.log"
        if t.get("scheduler") == "slurm":
            return d / f"{rj['run_id']}-{job_key}.out"
        job = next((j for j in rj["jobs"] if j.get("job_key") == job_key), {})
        server = job.get("job_id", "").split(".", 1)[1] if "." in job.get("job_id", "") else (t.get("server") or "pbs")
        return d / f"{job_key}.{server}.OU"

    def append_log(self, run_id: str, job_key: str, text: str) -> Path:
        p = self.log_path(run_id, job_key)
        with open(p, "a", newline="") as f:
            f.write(text)
        return p

    def write_csv(self, run_id: str, rows: list[dict[str, Any]]) -> None:
        sl = Path(self.run_json(run_id)["save_loc"])
        cols: list[str] = []
        for r in rows:
            for k in r:
                if k not in cols:
                    cols.append(k)
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["index", *cols])
        for i, r in enumerate(rows):
            w.writerow([i, *[r.get(c, "") for c in cols]])
        miles_credit().runs.atomic_write(str(sl / "training_log.csv"), buf.getvalue())

    def csv_rows(self, run_id: str) -> list[dict[str, Any]]:
        p = Path(self.run_json(run_id)["save_loc"]) / "training_log.csv"
        if not p.exists():
            return []
        rows = list(csv.DictReader(io.StringIO(p.read_text())))
        for r in rows:
            r.pop("index", None)
        return rows

    def train_epoch(
        self,
        run_id: str,
        index: int,
        epoch: int,
        batches: int = 10,
        step_s: float = 5.0,
        train_loss: float = 1.0,
        valid_loss: float | None = 1.1,
        progress_events: bool = True,
        alive: bool = True,
        tqdm: bool = True,
        proc: bool = True,
    ) -> None:
        """Simulate one epoch: progress events (every step_s), alive, tqdm frames, train.epoch, checkpoint, CSV."""
        j = self.job_of(run_id, index)
        jk = j["job_key"]
        js = self.jobs[j["job_id"]]
        if not proc:  # CREDIT without EventSink: only the CSV and the tqdm bar
            progress_events = alive = False
        for b in range(1, batches + 1):
            self.clock.advance(step_s)
            if progress_events:
                self.emit(run_id, jk, "proc", "train.progress", {
                    "epoch": epoch, "batch": b, "batches": batches,
                    "loss": {"mean": train_loss, "min": train_loss, "max": train_loss, "n": 1},
                    "loss_epoch": train_loss, "metrics": {}, "lr": 1e-4, "grad_norm": 1.0, "samples_per_s": 10.0})  # fmt: skip
            if tqdm:
                pct = int(100 * b / batches)
                self.append_log(run_id, jk, f"\rEpoch: {epoch} train_loss: {train_loss:.6f} lr: 0.000100000000: "
                                            f"{pct:3d}%|###| {b}/{batches} [00:{b:02d}<00:01,  2.00it/s]")  # fmt: skip
            if alive and b % max(1, int(60 / step_s)) == 0:
                self.emit(run_id, jk, "proc", "alive", {})
            used = (parse_ts(self.now()) - parse_ts(self._started_at(run_id, jk))).total_seconds()  # type: ignore[operator]
            js["walltime_used"] = f"{int(used // 3600):02d}:{int(used % 3600 // 60):02d}:{int(used % 60):02d}"
        if tqdm:
            self.append_log(run_id, jk, "\n")
        row = {"epoch": epoch, "train_loss": train_loss, "valid_loss": valid_loss if valid_loss is not None else "",
               "lr": 1e-4}  # fmt: skip
        if proc:
            self.emit(run_id, jk, "proc", "train.epoch", {"epoch": epoch, "row": row})
        self.write_csv(run_id, self.csv_rows(run_id) + [row])
        ckpt = Path(self.run_json(run_id)["save_loc"]) / "checkpoint.pt"
        ckpt.write_bytes(b"ckpt")
        if proc:
            self.emit(run_id, jk, "proc", "checkpoint.saved", {"path": str(ckpt), "epoch": epoch, "kind": "latest"})

    def rollout_progress(self, run_id: str, index: int, inits_done: int, inits_total: int, init: str | None = None,
                         steps: int = 40, init_range: tuple[str, str] | None = None, checkpoint: str | None = None,
                         checkpoint_epoch: int | None = None) -> None:  # fmt: skip
        """``rollout.progress`` as ``rollout_gen2.py`` writes it (``credit.events.EventSink.rollout_progress``)."""
        jk = self.job_of(run_id, index)["job_key"]
        self.emit(run_id, jk, "proc", "rollout.progress", {
            "inits_done": inits_done, "inits_total": inits_total, "init": init,
            "init_range": list(init_range) if init_range else None, "steps_per_init": steps,
            "checkpoint": checkpoint, "checkpoint_epoch": checkpoint_epoch})  # fmt: skip

    def rollout_forecast(self, run_id: str, index: int, init: str, inits_done: int, inits_total: int, steps: int = 40,
                         init_range: tuple[str, str] | None = None, checkpoint: str | None = None,
                         lead_hours: tuple[int, ...] = (6, 120, 240)) -> list[Path]:  # fmt: skip
        """One forecast of a rollout: NetCDF stubs under ``<save_loc>/forecasts/<YYYY-MM-DDTHH>/``, its log line,
        then ``rollout.progress``. *init* is ISO 8601 (``2020-01-01T00:00:00``). Returns the files."""
        jk = self.job_of(run_id, index)["job_key"]
        label = init[:13]
        out = Path(self.run_json(run_id)["save_loc"]) / "forecasts" / label
        out.mkdir(parents=True, exist_ok=True)
        files = []
        for fh in lead_hours:
            p = out / f"pred_{label}_{fh:03d}.nc"
            p.write_bytes(b"CDF\x01" + b"\0" * 2048)
            files.append(p)
        self.append_log(run_id, jk, f"INFO credit.rollout: init {label}: {steps} steps written\n")
        self.rollout_progress(run_id, index, inits_done, inits_total, init, steps, init_range, checkpoint)
        return files

    def _started_at(self, run_id: str, jk: str) -> str:
        p = self.run_dir(run_id) / "events" / f"{jk}.script.jsonl"
        if p.exists():
            for line in p.read_text().splitlines():
                ev = json.loads(line)
                if ev["type"] == "job.started":
                    return ev["ts"]
        return self.now()

    def stop_training(self, run_id: str, index: int, reason: str, epoch: int) -> None:
        jk = self.job_of(run_id, index)["job_key"]
        self.emit(run_id, jk, "proc", "train.stopped", {"reason": reason, "epoch": epoch})

    def error(self, run_id: str, index: int, exc_type: str, message: str, tb: str = "") -> None:
        jk = self.job_of(run_id, index)["job_key"]
        self.emit(run_id, jk, "proc", "error", {"exc_type": exc_type, "message": message, "traceback_tail": tb})

    # ------------------------------------------------------------------ streams
    def drop_streams(self) -> None:
        for s in list(self.streams):
            s.drop()

    def stall_streams(self) -> None:
        for s in list(self.streams):
            s.stalled = True


class FakeStream(Stream):
    """``follow``: a thin fake of ``credit.remote.follow``'s loop over the real ``_delta.run_delta``.

    The real loop blocks a thread on stdin and reads process-wide state for its whole life, so it can't share the
    process with other FakeHPCs; this one runs each tick inside ``FakeHPC.scope`` and handles control messages as
    ``follow`` does (``runs``/``add``/``remove``/``interval_s``/``log_tail_bytes``)."""

    def __init__(self, hpc: FakeHPC):
        self.hpc = hpc
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.cursors: dict[str, Any] = {}
        self.entries: dict[str, Any] = {}
        self.interval_s = 2.0
        self.log_tail_bytes = 16384
        self.task: asyncio.Task | None = None
        self.closed = False
        self.stalled = False
        self._rc: int | None = None
        self.controls: list[dict[str, Any]] = []
        hpc.streams.append(self)
        self._put({"type": "hello", "protocol": 1, "ts": hpc.now()})

    def _put(self, obj: dict[str, Any]) -> None:
        self.queue.put_nowait(json.loads(json.dumps(miles_credit().runs.jsonable(obj), allow_nan=False)))

    def _error(self, run_id: str | None, code: str, message: str) -> None:
        self._put({"type": "error", "run_id": run_id, "error": {"code": code, "message": message, "fix": None}})

    async def send(self, obj: dict[str, Any]) -> None:
        if self.closed:
            raise TransportError("crashed", "stream closed")
        self.controls.append(obj)
        if not isinstance(obj, dict):
            self._error(None, "bad_request", "bad control message")
            return
        with self.hpc.scope() as mc:
            index = mc.runs.ledger_index()
        for run_cursors in (obj.get("runs") or {}, obj.get("add") or {}):
            for run_id, cursor in run_cursors.items():
                if run_id not in index:
                    self._error(run_id, "not_found", f"no run {run_id!r} in the ledger")
                    continue
                self.entries[run_id], self.cursors[run_id] = index[run_id], cursor
        for run_id in obj.get("remove") or []:
            self.cursors.pop(run_id, None)
            self.entries.pop(run_id, None)
        if obj.get("interval_s"):
            self.interval_s = max(0.2, float(obj["interval_s"]))
        if obj.get("log_tail_bytes"):
            self.log_tail_bytes = int(obj["log_tail_bytes"])
        if self.task is None:
            self.task = asyncio.create_task(self._loop())

    def _tick(self) -> dict[str, Any]:
        frame = {}
        with self.hpc.scope() as mc:
            for run_id in list(self.cursors):
                try:
                    delta, _ = mc.delta.run_delta(self.entries[run_id], self.cursors[run_id], "all",
                                                  self.log_tail_bytes, [4 << 20])  # fmt: skip
                except Exception as exc:  # noqa: BLE001 - as follow: one bad run must not end the stream
                    self._error(run_id, "internal", f"{type(exc).__name__}: {exc}")
                    continue
                self.cursors[run_id] = delta["cursor"]
                if mc.delta.delta_changed(delta):
                    frame[run_id] = delta
                if delta["missing"]:  # reported once, then dropped
                    self.cursors.pop(run_id, None)
                    self.entries.pop(run_id, None)
        return frame

    async def _loop(self) -> None:
        last_sent = asyncio.get_running_loop().time()
        while not self.closed:
            if not self.stalled:
                frame = self._tick()
                now = asyncio.get_running_loop().time()
                if frame:
                    self._put({"type": "frame", "ts": self.hpc.now(), "runs": frame})
                    last_sent = now
                elif now - last_sent >= self.hpc.ping_s:
                    self._put({"type": "ping", "ts": self.hpc.now()})
                    last_sent = now
            await asyncio.sleep(self.interval_s)

    def drop(self) -> None:
        self.closed = True
        self._rc = 255
        self.queue.put_nowait(None)
        if self.task:
            self.task.cancel()

    async def readline(self) -> dict[str, Any] | None:
        if self.closed and self.queue.empty():
            return None
        return await self.queue.get()

    async def close(self, timeout_s: float = 5.0) -> None:
        if not self.closed:
            self.closed = True
            self._rc = 0
            self.queue.put_nowait(None)
        if self.task:
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task
        with contextlib.suppress(ValueError):
            self.hpc.streams.remove(self)

    @property
    def returncode(self) -> int | None:
        return self._rc


class FakeTransport(Transport):
    """A Transport backed by a ``FakeHPC`` (no subprocesses)."""

    kind = "ssh"

    def __init__(self, name: str, hpc: FakeHPC, python: str = "/fake/python"):
        super().__init__(HostProfile(name=name, transport="ssh", ssh=f"{name}.fake", python=python))
        self.hpc = hpc

    def login_command(self) -> str:
        return f"ssh -o ControlMaster=yes -o ControlPath=/tmp/credit-mcp-0/%C -o ControlPersist=8h -fN {self.profile.ssh}"

    def _gate(self) -> None:
        if not self.hpc.online:
            raise TransportError("unreachable", f"Cannot reach {self.host}: Network is unreachable", returncode=255)
        if self.hpc.needs_login:
            raise TransportError("needs_login", f"Permission denied (publickey,keyboard-interactive) on {self.host}",
                                 returncode=255)  # fmt: skip

    async def call(self, verb: str, request: dict[str, Any] | None, timeout_s: float = 60) -> dict[str, Any]:
        self._gate()
        await asyncio.sleep(0)
        return await self.hpc.handle(verb, request)

    async def open_stream(self, verb: str) -> Stream:
        self._gate()
        self.hpc.calls.append((verb, {}))
        return FakeStream(self.hpc)

    async def status(self) -> ConnectionStatus:
        if not self.hpc.online:
            return ConnectionStatus(host=self.host, state="unreachable", detail="Network is unreachable")
        if self.hpc.needs_login:
            return ConnectionStatus(host=self.host, state="needs_login", detail="no master",
                                    login_command=self.login_command())  # fmt: skip
        return ConnectionStatus(host=self.host, state="connected", detail="fake master", master_age_s=60.0)
