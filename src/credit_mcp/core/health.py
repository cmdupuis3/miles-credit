"""Derive a ``RunSnapshot`` (state, detail, progress, health) from what the cache holds for a run.

``gather(cache, run_id)`` collects the facts; ``derive(facts, now)`` is pure, so the rules are unit-testable.

Time references: health ages are measured against the run's ``as_of`` (the HPC clock at the last successful
sync or follow frame), not the laptop's ``now``. A laptop that has been offline for a day must not flag every
running run as ``lost``; it shows the old snapshot marked ``stale`` instead.
"""

from __future__ import annotations

import math
import statistics
from shlex import quote as q
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..models import Checkpoint, CliActions, EpochTail, JobView, Progress, RolloutProgress, RunSnapshot
from .cache import Cache
from .timeutil import fmt_hms, parse_hms, parse_ts
from .timeutil import num as _num
from .tqdm_parse import TqdmFrame, latest_frame

ALIVE_EVERY_S = 60.0
LOST_AFTER_S = 3 * ALIVE_EVERY_S
STALL_MIN_S = 15 * 60.0
STALL_FACTOR = 10.0
FINAL_STATES = {"completed", "failed", "cancelled", "stopped"}
ACTIVITY_TYPES = [
    "process.started",
    "train.progress",
    "train.epoch",
    "checkpoint.saved",
    "rollout.progress",
    "rollout.forecast",
    "rollout.step",
    "output.written",
    "preprocess.progress",
]
SCRIPT_TYPES = ["job.submitting", "job.submitted", "job.submit_failed", "job.started", "job.exited", "job.signaled"]
SUBMIT_INTENT_GRACE_S = 180.0  # submit_job times out after 120 s (remote-protocol.md "submit")


@dataclass
class RunFacts:
    run_id: str
    host: str
    ledger: dict[str, Any] | None = None
    run_json: dict[str, Any] | None = None
    sched: dict[str, dict[str, Any]] = field(default_factory=dict)  # job_id -> JobState (+ _updated_at)
    script_events: list[dict[str, Any]] = field(default_factory=list)
    progress_events: list[dict[str, Any]] = field(default_factory=list)  # oldest -> newest (recent window)
    epoch_events: list[dict[str, Any]] = field(default_factory=list)
    activity_last: dict[str, dict[str, Any]] = field(default_factory=dict)  # type -> newest event
    last_checkpoint: dict[str, Any] | None = None
    max_checkpoint_epoch: int | None = None
    stopped_events: list[dict[str, Any]] = field(default_factory=list)
    error_events: list[dict[str, Any]] = field(default_factory=list)
    has_child: bool = False
    cancelled_event: dict[str, Any] | None = None
    proc: dict[str, dict[str, Any]] = field(default_factory=dict)  # job_key -> proc summary
    csv_columns: list[str] = field(default_factory=list)
    csv_rows: list[list[Any]] = field(default_factory=list)
    logs: dict[str, dict[str, Any]] = field(default_factory=dict)
    as_of: str | None = None
    removed: bool = False
    missing: bool = False
    stale: bool = False
    partial_submit: dict[str, Any] | None = None
    rollout_checkpoint_epoch: int | None = None  # from another run's checkpoint.saved (gather)


def gather(cache: Cache, run_id: str) -> RunFacts | None:
    row = cache.run_row(run_id)
    if row is None:
        return None
    f = RunFacts(run_id=run_id, host=row["host"], ledger=row["ledger"], run_json=row["run_json"])
    f.removed = bool(row["removed"])
    f.missing = bool(row["missing"])
    f.as_of = row["as_of"]
    f.sched = cache.jobs(run_id)
    f.script_events = cache.events_of(run_id, SCRIPT_TYPES)
    f.progress_events = list(reversed(cache.events_of(run_id, ["train.progress"], limit=30, newest_first=True)))
    f.epoch_events = cache.events_of(run_id, ["train.epoch"])
    for t in ACTIVITY_TYPES:
        ev = cache.last_event(run_id, t)
        if ev:
            f.activity_last[t] = ev
    cps = cache.events_of(run_id, ["checkpoint.saved"])
    if cps:
        f.last_checkpoint = cps[-1]
        eps = [c["data"].get("epoch") for c in cps if isinstance(c["data"].get("epoch"), (int, float))]
        f.max_checkpoint_epoch = int(max(eps)) if eps else None
    f.stopped_events = cache.events_of(run_id, ["train.stopped"])
    f.error_events = cache.events_of(run_id, ["error"])
    f.has_child = cache.has_child(run_id)
    f.cancelled_event = cache.last_event(run_id, "run.cancelled")
    f.proc = cache.proc_summary(run_id)
    f.csv_columns, f.csv_rows = cache.csv(run_id)
    f.logs = cache.log_tails(run_id)
    f.partial_submit = cache.kv_get(f"partial_submit:{run_id}")
    rp = f.activity_last.get("rollout.progress")
    rd = (rp or {}).get("data") or {}
    if rp and rd.get("checkpoint") and rd.get("checkpoint_epoch") is None:
        # The checkpoint as it was when the rollout's process started (sync's `latest` mode may drop the first event).
        started = (f.proc.get(rp.get("job_key") or "") or {}).get("started") or rp.get("ts")
        f.rollout_checkpoint_epoch = cache.checkpoint_epoch(f.host, str(rd["checkpoint"]), started)
    return f


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


LIVE_JOB_STATES = ("queued", "held", "running", "unknown")


def settle_job_views(snap: RunSnapshot) -> RunSnapshot:
    """The job view (CONTRACTS "Run state and health") on a stored snapshot: a job that ended (``ended_at`` comes only
    from exit/signal markers) is finished, whatever scheduler state was cached. Snapshots saved before the rule existed
    still say ``running``."""
    settled = [job for job in snap.jobs if job.ended_at is not None and job.state in LIVE_JOB_STATES]
    for job in settled:
        job.state = "finished"
    if settled:
        snap.cli_actions = cli_actions(snap)  # the cancel lines list live jobs only
    return snap


def _finite(v: Any) -> bool:
    x = _num(v)
    return x is not None and math.isfinite(x)


def _is_nan(v: Any) -> bool:
    x = _num(v)
    return x is not None and not math.isfinite(x)


def _int(v: Any) -> int | None:
    x = _num(v)
    return int(x) if x is not None and math.isfinite(x) else None


def _secs(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    return (a - b).total_seconds()


def _fmt_ts(dt: datetime | None) -> str | None:
    return None if dt is None else dt.strftime("%Y-%m-%d %H:%M UTC")


def _range_text(idx: list[int]) -> str:
    if not idx:
        return ""
    if len(idx) == 1:
        return f"job {idx[0]}"
    if idx == list(range(idx[0], idx[-1] + 1)):
        return f"jobs {idx[0]}–{idx[-1]}"
    return "jobs " + ", ".join(str(i) for i in idx)


@dataclass
class _Job:
    view: JobView
    status: str  # running | queued | ok | failed | signaled | ended | removed | cancelled | gone | unknown
    cause: str | None = None
    walltime: bool = False
    started: bool = False
    exit_code: int | None = None


def _job_last(events: list[dict[str, Any]], job_key: str) -> dict[str, Any] | None:
    for ev in reversed(events):
        if ev.get("job_key") == job_key and str(ev.get("file") or "").endswith(".proc.jsonl"):
            return ev
    return None


def _csv_dicts(cols: list[str], rows: list[list[Any]]) -> list[dict[str, Any]]:
    return [dict(zip(cols, r)) for r in rows if isinstance(r, list)]


def _row_epoch(row: dict[str, Any]) -> int | None:
    return _int(row.get("epoch"))


# ---------------------------------------------------------------------------
# derive
# ---------------------------------------------------------------------------


def derive(f: RunFacts, now: datetime) -> RunSnapshot:
    rj = f.run_json or {}
    led = f.ledger or {}
    kind = rj.get("kind") or led.get("kind") or "train"
    if kind not in ("preprocess", "train", "rollout", "realtime"):
        kind = "train"
    target = rj.get("target") or {}
    epochs_total = _int(rj.get("epochs_total"))
    epochs_per_job = _int(rj.get("epochs_per_job"))
    as_of = parse_ts(f.as_of)
    ref = as_of or now
    notes: list[str] = []
    health: list[str] = []

    # ---- per-job views ---------------------------------------------------
    started: dict[str, dict[str, Any]] = {}
    exited: dict[str, dict[str, Any]] = {}
    signaled: dict[str, dict[str, Any]] = {}
    for ev in f.script_events:
        jk = ev.get("job_key") or ""
        t = ev["type"]
        if t == "job.started":
            started.setdefault(jk, ev)
        elif t == "job.exited":
            exited[jk] = ev
        elif t == "job.signaled":
            signaled[jk] = ev

    cancelled = rj.get("cancelled") or None
    if not cancelled and f.cancelled_event:
        d = f.cancelled_event.get("data") or {}
        cancelled = {"at": f.cancelled_event.get("ts"), "scope": d.get("scope", "all"), "job_ids": d.get("job_ids", [])}
    cancelled_ids = set((cancelled or {}).get("job_ids") or [])

    jobs: list[_Job] = []
    # submit.jsonl's job.submitted wins when run.json lags (remote-protocol.md "Jobs: submit.jsonl is authoritative").
    by_id: dict[str, dict[str, Any]] = {str(j.get("job_id")): dict(j) for j in rj.get("jobs") or [] if j.get("job_id")}
    for ev in f.script_events:
        if ev["type"] == "job.submitted":
            d = ev.get("data") or {}
            jid = str(d.get("job_id") or "")
            if jid and jid not in by_id:
                by_id[jid] = {"index": d.get("index"), "job_id": jid, "job_key": d.get("job_key"),
                              "depends_on": d.get("depends_on")}  # fmt: skip
    rj_jobs = sorted(by_id.values(), key=lambda j: _int(j.get("index")) or 0)
    if not rj_jobs and f.sched:
        rj_jobs = [{"index": i + 1, "job_id": jid, "job_key": jid.split(".")[0]} for i, jid in enumerate(f.sched)]
    log_text_all = "\n".join((lt.get("text") or "")[-20000:] for lt in f.logs.values())
    earlier_failed = False
    for j in rj_jobs:
        job_id = str(j.get("job_id") or "")
        jk = str(j.get("job_key") or job_id.split(".")[0])
        s = f.sched.get(job_id) or {}
        st = s.get("state") or "unknown"
        if st not in ("queued", "held", "running", "finished", "gone", "unknown"):
            st = "unknown"
        ev_start, ev_exit, ev_sig = started.get(jk), exited.get(jk), signaled.get(jk)
        code = _int((ev_exit or {}).get("data", {}).get("code")) if ev_exit else None
        sched_exit = _int(s.get("exit_status"))
        signal = (ev_sig or {}).get("data", {}).get("signal") if ev_sig else None
        view = JobView(
            index=_int(j.get("index")) or len(jobs) + 1,
            job_id=job_id,
            job_key=jk,
            state=st,
            raw_state=s.get("raw_state"),
            exit_status=code if code is not None else sched_exit,
            signal=signal,
            exec_host=s.get("exec_host") or ((ev_start or {}).get("data") or {}).get("host"),
            estimated_start=parse_ts(s.get("estimated_start")),
            started_at=parse_ts((ev_start or {}).get("ts")),
            ended_at=parse_ts((ev_exit or ev_sig or {}).get("ts")),
            walltime_used=s.get("walltime_used"),
            walltime_limit=s.get("walltime_limit") or target.get("walltime"),
            comment=s.get("comment"),
        )
        view.walltime_used_s, view.walltime_limit_s = parse_hms(view.walltime_used), parse_hms(view.walltime_limit)
        elapsed = _secs(view.ended_at, view.started_at)
        if elapsed is not None and elapsed >= 0 and (view.walltime_used_s is None or elapsed > view.walltime_used_s):
            # Sync stops asking the scheduler once a job has its exit marker, so a job that ran and ended between
            # syncs (laptop asleep) has no scheduler walltime; its own start and exit markers give it.
            view.walltime_used_s, view.walltime_used = elapsed, fmt_hms(elapsed, with_seconds=True)
        if (ev_exit or ev_sig) and st in LIVE_JOB_STATES:
            view.state = "finished"  # an exit or signal marker beats a scheduler state that hasn't caught up
        comment = (s.get("comment") or "").lower()
        used_s, lim_s = view.walltime_used_s, view.walltime_limit_s
        walltime = (
            ("walltime" in comment and ("exceed" in comment or "killed" in comment))
            or sched_exit == -29
            or (signal == "TERM" and used_s is not None and lim_s is not None and used_s >= lim_s - 180)
            or ("job killed: walltime" in log_text_all.lower() and jk in f.logs)
            or ("due to time limit" in ((f.logs.get(jk) or {}).get("text") or "").lower())
        )
        job_cancelled = job_id in cancelled_ids

        exit_code = code
        if ev_exit or ev_sig:  # job.signaled without job.exited is terminal too (remote-protocol.md "Batch scripts")
            if signal:
                status = "signaled"
                if walltime:
                    cause = f"walltime exceeded ({signal})"
                elif job_cancelled or cancelled:
                    cause = f"{signal} signal (cancelled)"
                else:
                    cause = f"{signal} signal (qdel, preemption or walltime)"
            elif code is not None and code != 0:
                status, cause = "failed", f"exit code {code}"
            else:
                status, cause = "ok", None
        elif st == "running":
            status, cause = "running", None
        elif st in ("queued", "held"):
            status = "cancelled" if job_cancelled else "queued"
            cause = "held: waiting on its dependency" if "s" in str(s.get("hold_types") or "") else None
            if st == "held" and cause is None:
                cause = "held"
        elif st == "finished":
            exit_code = sched_exit
            if sched_exit is None or sched_exit == 0:
                status, cause = "ok", None
            elif sched_exit >= 256 or sched_exit == -29 or walltime:
                status = "signaled"
                cause = "walltime exceeded" if walltime else _pbs_exit_cause(sched_exit)
                view.signal = view.signal or ("TERM" if sched_exit in (271, -29) or walltime else None)
            else:
                status, cause = "failed", _pbs_exit_cause(sched_exit)
        elif st == "gone":
            if ev_start:
                status = "ended"
                cause = "walltime exceeded" if walltime else "ended without an exit marker (node failure or kill -9?)"
            elif job_cancelled:
                status, cause = "cancelled", None
            elif earlier_failed:
                status, cause = "removed", "afterok dependency failed"
            else:
                status, cause = "gone", "the scheduler no longer knows this job and it left no markers"
        else:  # scheduler state unknown (query failed or not yet asked)
            if ev_start:
                status, cause = "running", None
            else:
                status, cause = ("cancelled", None) if job_cancelled else ("unknown", None)
        if status in ("failed", "signaled", "ended"):
            earlier_failed = True
        if status in ("failed", "signaled", "ended", "removed", "gone"):
            view.end_cause = cause
            view.walltime_exceeded = status in ("signaled", "ended") and bool(walltime)  # as `cause` says
        jobs.append(
            _Job(view=view, status=status, cause=cause, walltime=bool(walltime), started=ev_start is not None,
                 exit_code=exit_code)
        )  # fmt: skip

    # ---- csv / epoch rows -------------------------------------------------
    rows = _csv_dicts(f.csv_columns, f.csv_rows)
    latest_epoch: dict[str, Any] | None = rows[-1] if rows else None
    if f.epoch_events:
        ev = f.epoch_events[-1]
        d = ev.get("data") or {}
        ep = _int(d.get("epoch"))
        if ep is not None and (latest_epoch is None or (_row_epoch(latest_epoch) or -1) < ep):
            latest_epoch = {"epoch": ep, **(d.get("row") or {})}
    best = _best(rows)
    epochs_done = None
    if latest_epoch is not None and _row_epoch(latest_epoch) is not None:
        epochs_done = (_row_epoch(latest_epoch) or 0) + 1
    epochs_left = max(0, epochs_total - epochs_done) if epochs_total and epochs_done is not None else None
    chain_left = max(1, math.ceil(epochs_left / epochs_per_job)) if epochs_left is not None and epochs_per_job else None

    # ---- progress -------------------------------------------------------
    current = next((j for j in jobs if j.status == "running"), None)
    progress, frame = _progress(f, kind, current, latest_epoch)

    rollout = _rollout(f) if kind in ("rollout", "realtime") else None

    # ---- checkpoint -----------------------------------------------------
    last_cp = None
    if f.last_checkpoint:
        d = f.last_checkpoint.get("data") or {}
        last_cp = Checkpoint(
            path=str(d.get("path") or ""), epoch=_int(d.get("epoch")), kind=d.get("kind"),
            at=parse_ts(f.last_checkpoint.get("ts")),
        )  # fmt: skip
    cp_epoch = f.max_checkpoint_epoch
    cp_from_csv = False
    if cp_epoch is None and latest_epoch is not None and kind == "train":
        cp_epoch = _row_epoch(latest_epoch)
        cp_from_csv = cp_epoch is not None

    # ---- state (remote-protocol.md "Run state", applied in order) ---------------
    statuses = [j.status for j in jobs]
    removed = [j.view.index for j in jobs if j.status == "removed"]
    focus: _Job | None = None  # the last job that started (marker or exec host)
    for j in jobs:
        if j.started or j.view.exec_host:
            focus = j
    # A job's train.stopped / error come only from its own <job_key>.proc.jsonl.
    fk = focus.view.job_key if focus is not None else None
    stopped_ev = _job_last(f.stopped_events, fk) if fk else None
    error_ev = _job_last(f.error_events, fk) if fk else None
    stop_reason = None
    stopped_epoch = None
    if stopped_ev:
        sd = stopped_ev.get("data") or {}
        stop_reason = sd.get("reason")
        stopped_epoch = _int(sd.get("epoch"))
    error = None
    if error_ev:
        error = {**(error_ev.get("data") or {}), "job_key": error_ev.get("job_key"), "ts": error_ev.get("ts")}
    scope = (cancelled or {}).get("scope") or "all"
    has_cancel = f.cancelled_event is not None or bool(rj.get("cancelled"))
    active = "running" in statuses or "queued" in statuses
    state: str
    if has_cancel and (scope != "pending" or not active):  # pending-cancel doesn't preempt running/queued
        state = "cancelled"
    elif "running" in statuses:
        state = "running"
    elif "queued" in statuses:
        state = "queued"
    elif focus is not None:
        later_pending = any(j.status == "queued" for j in jobs if j.view.index > focus.view.index)
        exit_ok = focus.exit_code == 0 and focus.status == "ok"
        if exit_ok and (kind != "train" or stop_reason in ("completed", "early_stop")):
            state = "completed"
        elif focus.status == "signaled" or (stop_reason == "epochs_per_job" and not later_pending):
            state = "stopped"
        elif (focus.exit_code is not None and focus.exit_code != 0) or error_ev is not None:
            state = "failed"
        elif exit_ok and kind == "train" and stop_reason is None:
            if f.has_child:
                state = "stopped"  # a resumed parent is never judged by the CSV rule
            elif epochs_done is None:
                state = "unknown"  # no sink and no CSV
            elif epochs_total and epochs_done < epochs_total:
                state = "stopped"
            else:
                state = "completed"
        else:
            state = "unknown"
    else:
        state = "unknown"

    if state in ("failed", "stopped") and focus is not None and stop_reason in (None, "epochs_per_job"):
        if focus.status == "signaled":
            stop_reason = "walltime" if focus.walltime else f"signal {focus.view.signal or 'TERM'}"
        elif stop_reason is None:
            if error_ev is not None:
                stop_reason = "error"
            elif focus.exit_code is not None and focus.exit_code != 0:
                stop_reason = f"exit {focus.exit_code}"
    elif state == "cancelled" and not stop_reason:
        stop_reason = "cancelled"
    # ---- submit problems (CONTRACTS "Run state and health"): refused jobs, and intents that never got a job id -------
    submitted_idx = {_int(j.get("index")) for j in rj_jobs}
    intents: dict[int, dict[str, Any]] = {}
    refused: dict[int, dict[str, Any]] = {}
    for ev in f.script_events:
        d = ev.get("data") or {}
        idx = _int(d.get("index"))
        if idx is None:
            continue
        if ev["type"] == "job.submitting":
            intents[idx] = ev
        elif ev["type"] == "job.submit_failed":
            refused[idx] = ev
    submit_problem: dict[str, Any] | None = None
    for idx, ev in sorted(refused.items()):
        msg = str((ev.get("data") or {}).get("error") or "the scheduler refused the job")
        notes.append(f"Job {idx} was not submitted: {msg}")
        submit_problem = submit_problem or {"code": "partial_submit", "index": idx, "message": msg,
                                            "job_name": (intents.get(idx, {}).get("data") or {}).get("job_name")}
    for idx, ev in sorted(intents.items()):
        if idx in submitted_idx or idx in refused:
            continue
        age = _secs(ref, parse_ts(ev.get("ts")))
        if age is not None and age < SUBMIT_INTENT_GRACE_S:
            continue  # a submit may still be in progress
        name = (ev.get("data") or {}).get("job_name")
        msg = (f"Job {idx} ({name}) may or may not have been submitted: the intent was recorded but no job id came "
               "back. Check the scheduler for that job name before resubmitting.")  # fmt: skip
        notes.append(msg)
        submit_problem = submit_problem or {"code": "partial_submit", "index": idx, "job_name": name, "message": msg}
    if error is None and f.partial_submit:
        error = {"code": "partial_submit", **f.partial_submit}
    if error is None and submit_problem:
        error = submit_problem

    # ---- health ------------------------------------------------------------
    nan = stop_reason == "nan"
    if progress and (_is_nan(progress.loss) or _is_nan(progress.loss_epoch)):
        nan = True
    if rows and _is_nan(rows[-1].get("train_loss")):
        nan = True
    if frame and frame.nan:
        nan = True
    if error and "nan" in f"{error.get('message', '')}".lower().split():
        nan = True
    if nan:
        health.append("nan")
        notes.append("Loss is NaN" + (f" (stopped at epoch {stopped_epoch})" if stopped_epoch is not None else "") + ".")

    if state == "running" and current is not None:
        jk = current.view.job_key
        proc = f.proc.get(jk)
        if proc and proc.get("started"):  # lost requires process.started in the current job
            last_life = parse_ts(proc.get("last_alive")) or parse_ts(proc.get("last_ts"))
            silent = _secs(ref, last_life)
            if silent is not None and silent > LOST_AFTER_S:
                health.append("lost")
                notes.append(
                    f"The scheduler says job {current.view.index} is running, but the process has not reported "
                    f"for {silent / 60:.0f} min (heartbeat every {ALIVE_EVERY_S:.0f} s)."
                )
            else:
                stall = _stall(f, jk, ref, proc)
                if stall:
                    health.append("stalled")
                    notes.append(stall)
        risk = _walltime_risk(f, kind, current, epochs_total, epochs_per_job, progress, frame)
        if risk:
            health.append("walltime_risk")
            notes.append(risk)

    div = _diverging(rows)
    if div:
        health.append("diverging")
        notes.append(div)
    if f.missing:
        notes.append("The run directory no longer exists on the host.")

    # ---- detail ------------------------------------------------------------
    detail = _detail(
        state, kind, jobs, current, progress, epochs_total, epochs_done, cp_epoch, cp_from_csv, removed,
        focus, stop_reason, stopped_epoch, error, cancelled, rollout,
    )  # fmt: skip

    name = rj.get("name") or led.get("name") or f.run_id
    snap = RunSnapshot(
        run_id=f.run_id,
        host=f.host,
        name=str(name),
        kind=kind,
        state=state,  # type: ignore[arg-type]
        detail=detail,
        health=health or ["ok"],  # type: ignore[arg-type]
        health_notes=notes,
        created=parse_ts(rj.get("created") or led.get("created")),
        created_by=rj.get("created_by") or led.get("created_by"),
        config=rj.get("config") or led.get("config"),
        save_loc=rj.get("save_loc") or led.get("save_loc"),
        run_dir=led.get("run_dir"),
        target=target,
        epochs_total=epochs_total,
        epochs_per_job=epochs_per_job,
        epochs_left=epochs_left,
        chain_left=chain_left,
        jobs=[j.view for j in jobs],
        progress=progress,
        latest_epoch=latest_epoch,
        epoch_tail=_epoch_tail(rows, latest_epoch) if kind == "train" else None,
        best=best,
        last_checkpoint=last_cp,
        rollout=rollout,
        stop_reason=stop_reason,
        error=error,
        parent_run_id=rj.get("parent_run_id") or led.get("parent_run_id"),
        as_of=as_of,
        stale=f.stale,
        cli=f"credit status {f.run_id}",
    )
    snap.cli_actions = cli_actions(snap)
    return snap


# ---------------------------------------------------------------------------
# terminal commands (shown by the MCP tools and the GUI alike)
# ---------------------------------------------------------------------------


def cancel_cli(scheduler: str, job_ids: list[str]) -> str | None:
    """``qdel``/``scancel`` for these jobs; a ``local`` job id ``local-<pid>`` is a process group to TERM."""
    if not job_ids:
        return None
    ids = " ".join(q(j) for j in job_ids)
    if scheduler == "slurm":
        return f"scancel {ids}"
    if scheduler == "local":
        return "kill -TERM " + " ".join(q("-" + j.removeprefix("local-")) for j in job_ids)
    return f"qdel {ids}"


def cli_actions(run: RunSnapshot) -> CliActions:
    target = run.target or {}
    scheduler = str(target.get("scheduler") or "pbs")
    cluster = q(str(target.get("cluster") or run.host))
    live = [j for j in run.jobs if j.state in LIVE_JOB_STATES]
    resume = rollout = None
    if run.kind == "train":
        cfg = f"{run.run_dir}/config.yml" if run.run_dir else (run.config or "config.yml")
        resume = f"credit submit --cluster {cluster} -c {q(cfg)} --reload" + (
            f" --chain {run.chain_left}" if run.chain_left else "")  # fmt: skip
        if run.config:
            rollout = f"credit submit --cluster {cluster} -c {q(run.config)} --mode rollout"
    return CliActions(
        resume=resume,
        cancel=cancel_cli(scheduler, [j.job_id for j in live]),
        cancel_pending=cancel_cli(scheduler, [j.job_id for j in live if j.state != "running"]),
        rollout=rollout,
    )


def _pbs_exit_cause(code: int) -> str:
    if code == -29:
        return "walltime exceeded"
    if code > 256:
        sig = code - 256
        name = {9: "KILL", 15: "TERM", 6: "ABRT", 11: "SEGV"}.get(sig, str(sig))
        return f"killed by signal {name}"
    if code > 128:
        sig = code - 128
        name = {9: "KILL", 15: "TERM", 6: "ABRT", 11: "SEGV"}.get(sig, str(sig))
        return f"exit {code} (signal {name})"
    if code < 0:
        return f"scheduler exit status {code}"
    return f"exit code {code}"


def _loss_metric(rows: list[dict[str, Any]]) -> str | None:
    """valid_loss, else the first valid_*loss* column; only a column with a finite value in some row counts."""
    if not rows:
        return None
    if any(_finite(r.get("valid_loss")) for r in rows):
        return "valid_loss"
    for k in rows[-1]:
        if k.startswith("valid_") and "loss" in k and any(_finite(r.get(k)) for r in rows):
            return k
    return None


def _best(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    metric = _loss_metric(rows)
    if metric is None:
        return None
    cands = [(float(r[metric]), r) for r in rows if _finite(r.get(metric))]
    value, row = min(cands, key=lambda x: x[0])
    return {"epoch": _row_epoch(row), "metric": metric, "value": value}


TAIL_EPOCHS = 50


def _epoch_tail(rows: list[dict[str, Any]], latest_epoch: dict[str, Any] | None) -> EpochTail | None:
    """The last TAIL_EPOCHS values of the loss `best` uses, ending at `latest_epoch` (which may be a train.epoch row
    the CSV hasn't caught up with), so a sparkline moves when the epoch number does."""
    seq = rows[-TAIL_EPOCHS:]
    ep = _row_epoch(latest_epoch) if latest_epoch is not None else None
    last = _row_epoch(rows[-1]) if rows else None
    if ep is not None and (last is None or ep > last):
        seq = [*seq, latest_epoch][-TAIL_EPOCHS:]  # type: ignore[list-item]
    metric = _loss_metric(seq)
    if metric is None:
        return None
    return EpochTail(metric=metric, epochs=[_row_epoch(r) for r in seq], values=[_num(r.get(metric)) for r in seq])


def _progress(
    f: RunFacts, kind: str, current: _Job | None, latest_epoch: dict[str, Any] | None
) -> tuple[Progress | None, TqdmFrame | None]:
    # Events first (Tier 2).
    pe = f.progress_events
    jk = current.view.job_key if current else None
    frame = None
    if current is not None:
        lt = f.logs.get(jk or "") or {}
        frame = latest_frame(lt.get("text"), lt.get("current_frame"))
    if pe and (current is None or any(e.get("job_key") == jk for e in pe) or frame is None):
        last = pe[-1]
        d = last.get("data") or {}
        loss = d.get("loss")
        loss_mean = _num(loss.get("mean")) if isinstance(loss, dict) else _num(loss)
        p = Progress(
            epoch=_int(d.get("epoch")),
            batch=_int(d.get("batch")),
            batches=_int(d.get("batches")),
            loss=loss_mean,
            loss_epoch=_num(d.get("loss_epoch")),
            lr=_num(d.get("lr")),
            grad_norm=_num(d.get("grad_norm")),
            samples_per_s=_num(d.get("samples_per_s")),
            source="events",
            updated_at=parse_ts(last.get("ts")),
        )
        rate = _batch_rate(pe)
        if rate and p.batch is not None and p.batches:
            p.eta_epoch_s = max(0.0, (p.batches - p.batch) / rate)
        return p, frame
    # Non-train Tier-2 progress.
    for t in ("preprocess.progress", "rollout.step"):
        ev = f.activity_last.get(t)
        if ev:
            d = ev.get("data") or {}
            if t == "preprocess.progress":
                return Progress(batch=_int(d.get("batch")), batches=_int(d.get("batches")), source="events",
                                updated_at=parse_ts(ev.get("ts"))), frame  # fmt: skip
            fc = f.activity_last.get("rollout.forecast")
            steps = _int(((fc or {}).get("data") or {}).get("steps"))
            return Progress(batch=_int(d.get("step")), batches=steps, source="events",
                            updated_at=parse_ts(ev.get("ts"))), frame  # fmt: skip
    # Tier 0: the tqdm bar in the scheduler log.
    if frame is not None and frame.phase in (None, "train", "valid"):
        lt = f.logs.get(jk or "") or {}
        upd = parse_ts(lt.get("frame_at") or lt.get("updated_at"))
        p = Progress(
            epoch=frame.epoch,
            batch=frame.n,
            batches=frame.total,
            loss=None,
            loss_epoch=frame.loss if frame.phase != "valid" else None,
            lr=frame.lr,
            eta_epoch_s=frame.remaining_s,
            source="tqdm",
            updated_at=upd,
        )
        if frame.phase == "valid":
            p = p.model_copy(update={"phase": "valid"})
        return p, frame
    if latest_epoch is not None and kind == "train" and _row_epoch(latest_epoch) is not None:
        lr = _num(latest_epoch.get("lr"))
        return Progress(epoch=_row_epoch(latest_epoch), loss_epoch=_num(latest_epoch.get("train_loss")), lr=lr,
                        source="csv"), frame  # fmt: skip
    return None, frame


def _iso(v: Any) -> str | None:
    return None if v is None or v == "" else str(v)


def _rollout(f: RunFacts) -> RolloutProgress | None:
    """The latest ``rollout.progress`` (remote-protocol.md "rollout.progress"), as ``RunSnapshot.rollout``."""
    ev = f.activity_last.get("rollout.progress")
    if not ev:
        return None
    d = ev.get("data") or {}
    rng = d.get("init_range") if isinstance(d.get("init_range"), list) else []
    epoch = _int(d.get("checkpoint_epoch"))
    return RolloutProgress(
        inits_done=_int(d.get("inits_done")),
        inits_total=_int(d.get("inits_total")),
        last_init=_iso(d.get("init")),
        first_init=_iso(rng[0]) if len(rng) == 2 else None,
        last_init_planned=_iso(rng[1]) if len(rng) == 2 else None,
        steps_per_init=_int(d.get("steps_per_init")),
        checkpoint=_iso(d.get("checkpoint")),
        checkpoint_epoch=epoch if epoch is not None else f.rollout_checkpoint_epoch,
        at=parse_ts(ev.get("ts")),
    )


def _batch_rate(pe: list[dict[str, Any]]) -> float | None:
    """Batches per second from the last two progress events of the same epoch."""
    if len(pe) < 2:
        return None
    a, b = pe[-2], pe[-1]
    da, db = a.get("data") or {}, b.get("data") or {}
    if da.get("epoch") != db.get("epoch"):
        return None
    dt = _secs(parse_ts(b.get("ts")), parse_ts(a.get("ts")))
    dn = (_num(db.get("batch")) or 0) - (_num(da.get("batch")) or 0)
    if not dt or dt <= 0 or dn <= 0:
        return None
    return dn / dt


def _progress_interval(pe: list[dict[str, Any]]) -> float | None:
    ts = [parse_ts(e.get("ts")) for e in pe]
    ts = [t for t in ts if t is not None]
    diffs = [(b - a).total_seconds() for a, b in zip(ts, ts[1:]) if (b - a).total_seconds() > 0]
    return statistics.median(diffs) if diffs else None


def _stall(f: RunFacts, jk: str, ref: datetime, proc: dict[str, Any]) -> str | None:
    last_alive = parse_ts(proc.get("last_alive"))
    if last_alive is None or (_secs(ref, last_alive) or 0) > LOST_AFTER_S:
        return None
    last_act = None
    for ev in f.activity_last.values():
        if ev.get("job_key") not in (jk, None):
            continue
        t = parse_ts(ev.get("ts"))
        if t and (last_act is None or t > last_act):
            last_act = t
    if last_act is None:
        last_act = parse_ts(proc.get("started"))
    if last_act is None:
        return None
    interval = _progress_interval([e for e in f.progress_events if e.get("job_key") == jk]) or 5.0
    threshold = max(STALL_MIN_S, STALL_FACTOR * interval)
    quiet = _secs(ref, last_act) or 0
    if quiet > threshold:
        return (
            f"The process is alive but has made no progress for {quiet / 60:.0f} min "
            f"(threshold {threshold / 60:.0f} min). A long validation pass, a data-loading hang or a "
            f"collective deadlock are the usual causes."
        )
    return None


def _diverging(rows: list[dict[str, Any]]) -> str | None:
    pts = [(_num(r.get("train_loss")), _num(r.get("valid_loss")), _row_epoch(r)) for r in rows]
    pts = [p for p in pts if p[0] is not None and p[1] is not None and math.isfinite(p[0]) and math.isfinite(p[1])]
    if len(pts) < 4:
        return None
    last = pts[-4:]
    v_up = all(last[i + 1][1] > last[i][1] for i in range(3))  # type: ignore[operator]
    t_down = all(last[i + 1][0] < last[i][0] for i in range(3))  # type: ignore[operator]
    if v_up and t_down:
        return (
            f"valid_loss rose for 3 epochs in a row ({last[0][1]:.4g} → {last[-1][1]:.4g}) while train_loss fell "
            f"({last[0][0]:.4g} → {last[-1][0]:.4g}): likely overfitting or a learning-rate problem."
        )
    return None


def _epoch_seconds(f: RunFacts, jk: str, progress: Progress | None, frame: TqdmFrame | None) -> float | None:
    eps = [e for e in f.epoch_events if e.get("job_key") == jk]
    ts = [parse_ts(e.get("ts")) for e in eps]
    ts = [t for t in ts if t]
    if len(ts) >= 2:
        return (ts[-1] - ts[0]).total_seconds() / (len(ts) - 1)
    pe = [e for e in f.progress_events if e.get("job_key") == jk]
    rate = _batch_rate(pe)
    if rate and progress and progress.batches:
        return progress.batches / rate
    if len(ts) == 1:
        # One finished epoch in this job: measure from process start (includes start-up, so errs long).
        start = parse_ts((f.proc.get(jk) or {}).get("started"))
        if start is not None and ts[0] > start:
            return (ts[0] - start).total_seconds()
    if frame and frame.rate_it_s and frame.total:
        return frame.total / frame.rate_it_s
    return None


def _walltime_risk(
    f: RunFacts,
    kind: str,
    current: _Job,
    epochs_total: int | None,
    epochs_per_job: int | None,
    progress: Progress | None,
    frame: TqdmFrame | None,
) -> str | None:
    if kind != "train" or not epochs_per_job:
        return None
    used = parse_hms(current.view.walltime_used)
    limit = parse_hms(current.view.walltime_limit)
    if used is None or limit is None:
        return None
    jk = current.view.job_key
    epoch_s = _epoch_seconds(f, jk, progress, frame)
    if not epoch_s or epoch_s <= 0:
        return None
    cur_epoch = progress.epoch if progress and progress.epoch is not None else (frame.epoch if frame else None)
    if cur_epoch is None:
        return None
    # The epoch this job started at.
    job_epochs = [_int((e.get("data") or {}).get("epoch")) for e in f.progress_events + f.epoch_events
                  if e.get("job_key") == jk]  # fmt: skip
    job_epochs = [e for e in job_epochs if e is not None]
    start = min(job_epochs) if job_epochs else (current.view.index - 1) * epochs_per_job
    end = start + epochs_per_job
    if epochs_total:
        end = min(end, epochs_total)
    frac = 0.0
    if progress and progress.batch is not None and progress.batches:
        frac = min(1.0, progress.batch / progress.batches)
    elif frame and frame.n is not None and frame.total:
        frac = min(1.0, frame.n / frame.total)
    left_epochs = max(0.0, (end - cur_epoch) - frac)
    need = left_epochs * epoch_s
    left_wall = limit - used
    if need > left_wall:
        fit = int((limit * 0.9) // epoch_s)
        return (
            f"At ~{epoch_s / 60:.0f} min/epoch this job needs {fmt_hms(need)} for its remaining "
            f"{left_epochs:.1f} epochs but has {fmt_hms(left_wall)} of walltime left; it will likely be killed "
            f"around epoch {cur_epoch + int(left_wall // epoch_s) + 1}. Suggest trainer.num_epoch: {max(1, fit)}."
        )
    return None


def _detail(
    state: str,
    kind: str,
    jobs: list[_Job],
    current: _Job | None,
    progress: Progress | None,
    epochs_total: int | None,
    epochs_done: int | None,
    cp_epoch: int | None,
    cp_from_csv: bool,
    removed: list[int],
    focus: _Job | None,
    stop_reason: str | None,
    stopped_epoch: int | None,
    error: dict[str, Any] | None,
    cancelled: dict[str, Any] | None,
    rollout: RolloutProgress | None = None,
) -> str:
    n = len(jobs)
    parts: list[str] = []
    cp_text = None
    if cp_epoch is not None:
        # A count ("after 2 epochs"), not an index, so it can't be confused with the 0-based `epoch` fields.
        n_cp = cp_epoch + 1
        cp_text = f"last checkpoint after {n_cp} epoch{'s' if n_cp != 1 else ''}" + (
            " (per training_log.csv)" if cp_from_csv else ""
        )
    epochs_text = f"{epochs_done} of {epochs_total} epochs done" if epochs_done and epochs_total else None
    inits_text = None
    if rollout is not None and rollout.inits_done is not None:
        of = f" of {rollout.inits_total}" if rollout.inits_total else ""
        inits_text = f"{rollout.inits_done}{of} inits written"
    if state == "queued":
        q = next((j for j in jobs if j.status == "queued"), None)
        parts.append("Queued")
        if q is not None:
            if n > 1:
                parts.append(f"job {q.view.index} of {n}")
            if q.cause:
                parts.append(q.cause)
            if q.view.estimated_start:
                parts.append(f"est. start {_fmt_ts(q.view.estimated_start)}")
        if epochs_text:
            parts.append(epochs_text)
    elif state == "running":
        if kind == "train" and progress and progress.epoch is not None:
            parts.append(f"Epoch {progress.epoch + 1}" + (f" of {epochs_total}" if epochs_total else ""))
        elif inits_text:
            parts.append(f"Running · {inits_text}")
        elif kind != "train" and progress and progress.batch is not None:
            parts.append(f"Running · step {progress.batch}" + (f" of {progress.batches}" if progress.batches else ""))
        else:
            parts.append("Running")
        if current is not None:
            if n > 1:
                parts.append(f"job {current.view.index} of {n}")
            used, lim = parse_hms(current.view.walltime_used), parse_hms(current.view.walltime_limit)
            if used is not None:
                parts.append(f"walltime {fmt_hms(used)}" + (f" of {fmt_hms(lim)}" if lim else ""))
    elif state in ("failed", "stopped") and not (state == "stopped" and focus is not None and focus.status == "ok"):
        head = "Failed" if state == "failed" else "Stopped"
        if focus is not None and n > 1:
            head += f" · job {focus.view.index} of {n}"
        cause = focus.cause if focus is not None else None
        if stop_reason == "nan":
            cause = "NaN loss"
        elif error and error.get("exc_type") and (focus is None or focus.status != "signaled"):
            msg = str(error.get("message") or "").strip().splitlines()
            cause = f"{error.get('exc_type')}: {msg[0][:120]}" if msg else str(error.get("exc_type"))
        parts.append(f"{head}: {cause}" if cause else head)
        if cp_text:
            parts.append(cp_text)
        if inits_text:
            parts.append(inits_text)
        if removed:
            parts.append(f"{_range_text(removed)} removed (afterok)")
    elif state == "stopped":
        parts.append(f"Stopped after epoch {epochs_done} of {epochs_total}" if epochs_done and epochs_total else "Stopped")
        parts.append("chain ended; resume to continue")
    elif state == "completed":
        if stop_reason == "early_stop":
            parts.append("Completed · early stop" + (f" at epoch {stopped_epoch + 1}" if stopped_epoch is not None else ""))
        elif kind == "train" and epochs_done:
            parts.append(f"Completed · {epochs_done} epochs")
        elif inits_text:
            parts.append(f"Completed · {inits_text}")
        else:
            parts.append("Completed")
    elif state == "cancelled":
        parts.append("Cancelled")
        if cancelled and cancelled.get("scope") == "pending":
            parts.append("pending jobs only")
        if cp_text:
            parts.append(cp_text)
        if inits_text:
            parts.append(inits_text)
    else:
        parts.append("State unknown")
        if not jobs:
            parts.append("no jobs recorded")
        else:
            odd = next((j for j in jobs if j.status in ("gone", "unknown", "ended")), None)
            parts.append((odd.cause if odd else None) or "scheduler state unavailable")
    if error and error.get("code") == "partial_submit":
        parts.append("some jobs failed to submit")
    return " · ".join(parts)
