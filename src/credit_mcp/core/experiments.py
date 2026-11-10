"""Experiments: the runs that share a ``save_loc``, with what needs the person and where each is in its lifecycle.

The HPC ledger has runs, not experiments. Claude (``list_experiments``) and CREDIT Studio (``GET /api/experiments``)
both read this grouping, so they agree on which experiment needs the person and why. Configs with no run yet, and
stages that need file probes (the scaler file, scores), can't be seen from runs; each stage's ``why`` says what it
was judged from. Presentation (labels, colours, where a run is, CLI hints, tabs) stays in the GUI.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from ..models import Experiment, ExperimentStage, RunSnapshot

LIVE = ("running", "queued", "planned")
SNAPSHOT_DIR = "/.credit/runs/"


def _ts(t: datetime | None) -> float | None:
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp()


def activity_of(r: RunSnapshot) -> datetime | None:
    """The latest moment we know something happened in this run (else its ``as_of``)."""
    ts: list[datetime | None] = [r.created, r.progress.updated_at if r.progress else None,
                                 r.last_checkpoint.at if r.last_checkpoint else None]  # fmt: skip
    for j in r.jobs:
        ts += [j.started_at, j.ended_at]
    best = max((t for t in ts if t is not None and (_ts(t) or 0) > 0), key=_ts, default=None)
    return best or r.as_of


def approval_touches(a: Mapping[str, Any], runs: list[RunSnapshot], save_loc: str | None) -> bool:
    """Whether an approval concerns these runs: start_run of a plan into the save_loc or resuming one of them,
    cancel_run of one, or a config edit of a run's config or a file under the save_loc."""
    ids = {r.run_id for r in runs}
    args = a.get("args") or {}
    summary = a.get("summary") or {}
    if isinstance(args.get("run_id"), str) and args["run_id"] in ids:
        return True
    if isinstance(summary.get("run_id"), str) and summary["run_id"] in ids:
        return True
    plan = summary.get("plan")
    if isinstance(plan, Mapping):
        if plan.get("parent_run_id") and plan["parent_run_id"] in ids:
            return True
        if save_loc and plan.get("save_loc") == save_loc:
            return True
    path = args.get("path") if isinstance(args.get("path"), str) else None
    if path and (any(r.config == path for r in runs) or (save_loc and path.startswith(save_loc + "/"))):
        return True
    return False


def _status_of_run(r: RunSnapshot) -> str:
    return {"completed": "done", "running": "active", "queued": "wait", "planned": "wait", "failed": "fail",
            "stopped": "fail", "cancelled": "fail"}.get(r.state, "todo")  # fmt: skip


def stages(runs: list[RunSnapshot], config: str | None) -> list[ExperimentStage]:
    """The lifecycle strip from the experiment's runs (newest first) and its config."""

    def newest(kind: str) -> RunSnapshot | None:
        return next((r for r in runs if r.kind == kind), None)

    def any_started(kind: str) -> bool:
        return any(r.kind == kind and any(j.started_at or j.state == "running" or j.exec_host for j in r.jobs)
                   for r in runs)  # fmt: skip

    def done_kind(kind: str) -> bool:
        return any(r.kind == kind and r.state == "completed" for r in runs)

    trained = any_started("train") or done_kind("train")
    out: list[tuple[str, str, str]] = [
        ("configure", "done" if config else "todo", f"config: {config}" if config else "no config recorded on any run"),
        ("check", "done" if trained else "todo",
         "a training job started with this config" if trained else "not checked from here yet"),
    ]

    pre = newest("preprocess")
    pre_status, pre_why = "todo", "no preprocess run, and no training has started"
    if pre and pre.state != "completed" and not trained:
        pre_status, pre_why = _status_of_run(pre), f"preprocess run {pre.run_id} is {pre.state}"
    elif done_kind("preprocess"):
        pre_status, pre_why = "done", "a preprocess run completed"
    elif trained:
        pre_status, pre_why = "done", "training started, so the scaler file was there"
    out.append(("preprocess", pre_status, pre_why))

    train = newest("train")
    train_status, train_why = "todo", "no train run yet"
    if train:
        train_status = ("done" if done_kind("train") and train.state not in ("running", "queued")
                        else _status_of_run(train))  # fmt: skip
        train_why = f"train run {train.run_id} is {train.state}"
    out.append(("train", train_status, train_why))

    roll = newest("rollout")
    out.append(("rollout", _status_of_run(roll) if roll else "todo",
                f"rollout run {roll.run_id} is {roll.state}" if roll else "no rollout run yet"))  # fmt: skip
    out.append(("evaluate", "todo", "scores are not available from the studio yet"))

    # The first not-yet stage after the last finished one is where the experiment is: mark it "next".
    last_done = max((i for i, s in enumerate(out) if s[1] != "todo"), default=-1)
    nxt = next((i for i, s in enumerate(out) if i > last_done and s[1] == "todo"), -1)
    if nxt >= 0 and (last_done < 0 or out[last_done][1] == "done"):
        out[nxt] = (out[nxt][0], "next", out[nxt][2])
    return [ExperimentStage(key=k, status=s, why=w) for k, s, w in out]  # type: ignore[arg-type]


def editable_path(config: str | None, runs: list[RunSnapshot]) -> tuple[str | None, bool]:
    """The experiment's file to edit: its own config, not the snapshot a run was submitted with.
    Returns ``(path, is_snapshot)``. A run whose own config is not a snapshot edits that one instead (the GUI)."""
    cands = [p for p in [config, *(r.config for r in runs)] if p]
    own = next((p for p in cands if SNAPSHOT_DIR not in p), None)
    if own:
        return own, False
    return (cands[0] if cands else None), bool(cands)


def _sort_key(x: Experiment, focus_state: str) -> tuple[int, float, str, str]:
    rank = 0 if x.attention else 1 if focus_state in LIVE else 2
    return rank, -(_ts(x.updated) or 0), x.name.casefold(), x.name


def group_experiments(runs: Iterable[RunSnapshot], approvals: Iterable[Mapping[str, Any]] = ()) -> list[Experiment]:
    """Group runs by ``save_loc`` (``run:<run_id>`` without one). Needs-you first (failed, stopped, a health flag,
    an approval), then live, then the rest by last update, then name."""
    groups: dict[str, list[RunSnapshot]] = {}
    for r in runs:
        groups.setdefault(r.save_loc or f"run:{r.run_id}", []).append(r)
    pending = [a for a in approvals if a.get("state") in ("pending", "running")]
    out: list[tuple[Experiment, str]] = []
    for key, members in groups.items():
        ordered = sorted(members, key=lambda r: -(_ts(r.created) or 0))
        newest = ordered[0]
        focus = next((r for r in ordered if r.state in LIVE), newest)
        train = next((r for r in ordered if r.kind == "train"), None)
        save_loc = newest.save_loc
        mine = [a for a in pending if approval_touches(a, ordered, save_loc)]
        why: list[str] = []
        if focus.state == "failed":
            why.append("failed")
        if focus.state == "stopped":
            why.append("stopped")
        for r in ordered:
            if r.state in LIVE:
                why += [h.replace("_", " ", 1) for h in r.health if h != "ok"]
        if mine:
            why.append("approval waiting" if len(mine) == 1 else f"{len(mine)} approvals waiting")
        config = train.config if train and train.config is not None else newest.config
        acts = [t for t in (activity_of(r) for r in ordered) if t is not None]
        path, snapshot = editable_path(config, ordered)
        x = Experiment(
            key=key,
            name=save_loc.rstrip("/").rsplit("/", 1)[-1] if save_loc else newest.name,
            save_loc=save_loc,
            config=config,
            host=focus.host,
            run_ids=[r.run_id for r in ordered],
            focus_run_id=focus.run_id,
            train_run_id=train.run_id if train else None,
            attention=why,
            approval_ids=[str(a.get("approval_id")) for a in mine],
            updated=max(acts, key=lambda t: _ts(t) or 0) if acts else None,
            stale=any(r.stale for r in ordered),
            stages=stages(ordered, config),
            editable_config=path,
            editable_config_is_snapshot=snapshot,
        )
        out.append((x, focus.state))
    return [x for x, _ in sorted(out, key=lambda p: _sort_key(*p))]
