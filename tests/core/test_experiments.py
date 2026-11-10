"""Experiments grouped from runs: focus, attention, approvals, the lifecycle strip and the config to edit
(ported from credit-gui's former src/lib/experiments.ts tests)."""

from typing import Any

from credit_mcp.core.experiments import activity_of, approval_touches, editable_path, group_experiments, stages
from credit_mcp.models import RunSnapshot

STARTED = [{"index": 1, "job_id": "1.pbs", "job_key": "1", "state": "running", "raw_state": "R", "exec_host": "c1",
            "started_at": "2026-11-04T10:05:00Z", "walltime_used": "01:00:00", "walltime_limit": "12:00:00"}]


def run(**p: Any) -> RunSnapshot:
    base: dict[str, Any] = {
        "run_id": "train-1", "host": "casper", "name": "exp", "kind": "train", "state": "running",
        "created": "2026-11-04T10:00:00Z", "created_by": "cli", "config": "/s/exp/config.yml", "save_loc": "/s/exp",
        "run_dir": "/s/exp/.credit/runs/train-1", "target": {"cluster": "casper"}, "epochs_total": 10,
        "epochs_per_job": 5, "as_of": "2026-11-04T12:00:00Z",
    }  # fmt: skip
    return RunSnapshot.model_validate({**base, **p})


def approval(**p: Any) -> dict[str, Any]:
    return {"approval_id": "appr-1", "action": "cancel_run", "host": "casper", "args": {"run_id": "b"},
            "summary": {"title": "Cancel run b"}, "state": "pending", **p}  # fmt: skip


def test_groups_runs_by_save_loc_and_picks_the_live_run_as_focus() -> None:
    xs = group_experiments([
        run(run_id="train-old", state="stopped", created="2026-11-01T00:00:00Z"),
        run(run_id="train-new", state="running", created="2026-11-03T00:00:00Z", jobs=STARTED),
        run(run_id="roll", kind="rollout", state="completed", save_loc="/s/other", created="2026-11-02T00:00:00Z"),
    ])
    assert [x.name for x in xs] == ["exp", "other"]
    assert xs[0].focus_run_id == "train-new" and xs[0].train_run_id == "train-new"
    assert xs[0].run_ids == ["train-new", "train-old"]
    assert xs[0].attention == []  # the stopped run isn't the focus
    assert xs[1].key == "/s/other" and xs[1].train_run_id is None and xs[1].config == "/s/exp/config.yml"


def test_a_run_without_save_loc_is_its_own_experiment() -> None:
    [x] = group_experiments([run(run_id="r9", save_loc=None, name="loose")])
    assert (x.key, x.name, x.save_loc) == ("run:r9", "loose", None)


def test_sorts_experiments_that_need_the_user_first() -> None:
    xs = group_experiments([
        run(run_id="a", save_loc="/s/a", state="running"),
        run(run_id="b", save_loc="/s/b", state="completed"),
        run(run_id="c", save_loc="/s/c", state="failed"),
        run(run_id="d", save_loc="/s/d", state="running", health=["stalled"]),
    ])
    assert [x.key for x in xs] == ["/s/c", "/s/d", "/s/a", "/s/b"]
    assert xs[0].attention == ["failed"]
    assert xs[1].attention == ["stalled"]


def test_attention_words_and_order() -> None:
    [x] = group_experiments(
        [run(run_id="a", state="stopped", created="2026-11-04T11:00:00Z"),
         run(run_id="b", state="completed", health=["walltime_risk"], created="2026-11-04T09:00:00Z")],
        [approval(approval_id="appr-1", args={"run_id": "a"}), approval(approval_id="appr-2", args={"run_id": "b"})],
    )
    assert x.attention == ["stopped", "2 approvals waiting"]  # health counts on live runs only
    [y] = group_experiments([run(run_id="a", health=["ok", "walltime_risk", "nan"])])
    assert y.attention == ["walltime risk", "nan"]


def test_ties_a_pending_approval_to_its_experiment() -> None:
    xs = group_experiments([run(run_id="a", save_loc="/s/a"), run(run_id="b", save_loc="/s/b", state="completed")],
                           [approval()])  # fmt: skip
    assert xs[0].key == "/s/b"
    assert xs[0].attention == ["approval waiting"] and xs[0].approval_ids == ["appr-1"]
    done = group_experiments([run(run_id="b", save_loc="/s/b", state="completed")], [approval(state="done")])
    assert done[0].attention == [] and done[0].approval_ids == []


def test_which_approvals_touch_an_experiment() -> None:
    runs = [run(run_id="r1", config="/s/exp/config.yml")]
    touches = lambda **p: approval_touches(approval(**p), runs, "/s/exp")  # noqa: E731
    assert touches(args={"run_id": "r1"})
    assert touches(args={}, summary={"run_id": "r1"})
    assert touches(args={"plan_id": "p"}, summary={"plan": {"parent_run_id": "r1", "save_loc": "/x"}})
    assert touches(args={"plan_id": "p"}, summary={"plan": {"save_loc": "/s/exp"}})
    assert touches(args={"path": "/s/exp/config.yml"})
    assert touches(args={"path": "/s/exp/other.yml"})
    assert not touches(args={"path": "/s/exp2/config.yml"})
    assert not touches(args={"run_id": "r2"}, summary={"plan": {"save_loc": "/s/other"}})


def test_updated_is_the_latest_activity() -> None:
    r = run(jobs=[{**STARTED[0], "ended_at": "2026-11-04T11:30:00Z"}])
    assert activity_of(r).isoformat() == "2026-11-04T11:30:00+00:00"
    assert activity_of(run(created=None)).isoformat() == "2026-11-04T12:00:00+00:00"  # else as_of
    [x] = group_experiments([r, run(run_id="t2", created="2026-11-04T08:00:00Z")])
    assert x.updated.isoformat() == "2026-11-04T11:30:00+00:00"
    [y] = group_experiments([run(stale=True), run(run_id="t2")])
    assert y.stale


def test_derives_the_lifecycle_strip_from_runs() -> None:
    def statuses(runs: list[RunSnapshot], config: str | None = "/s/exp/config.yml") -> list[str]:
        return [s.status for s in stages(runs, config)]

    assert statuses([run(jobs=STARTED)]) == ["done", "done", "done", "active", "todo", "todo"]
    assert statuses([run(state="completed", jobs=STARTED)]) == ["done", "done", "done", "done", "next", "todo"]
    assert statuses([run(state="queued")]) == ["done", "todo", "todo", "wait", "todo", "todo"]
    assert statuses([run(state="stopped", jobs=STARTED)], "c")[3] == "fail"
    assert statuses([], None) == ["next", "todo", "todo", "todo", "todo", "todo"]
    pre = [run(run_id="p1", kind="preprocess", state="running")]
    assert statuses(pre) == ["done", "todo", "active", "todo", "todo", "todo"]
    s = stages([run(run_id="r1", kind="rollout", state="completed")], None)
    assert [(x.key, x.status) for x in s][4] == ("rollout", "done")
    assert s[0].why == "no config recorded on any run" and s[4].why == "rollout run r1 is completed"
    trained = stages([run(state="completed", jobs=STARTED)], "/s/exp/config.yml")
    assert [x.key for x in trained] == ["configure", "check", "preprocess", "train", "rollout", "evaluate"]
    assert [x.why for x in trained] == [
        "config: /s/exp/config.yml", "a training job started with this config",
        "training started, so the scaler file was there", "train run train-1 is completed", "no rollout run yet",
        "scores are not available from the studio yet"]  # fmt: skip


def test_edits_the_experiment_config_never_a_run_snapshot() -> None:
    resumed = run(run_id="r2", config="/s/exp/.credit/runs/train-1/config.yml")
    first = run(run_id="r1", config="/s/exp/config.yml")
    assert editable_path(resumed.config, [resumed, first]) == ("/s/exp/config.yml", False)
    assert editable_path(resumed.config, [resumed]) == ("/s/exp/.credit/runs/train-1/config.yml", True)
    assert editable_path(None, [run(config=None)]) == (None, False)
    [x] = group_experiments([resumed.model_copy(update={"created": first.created.replace(day=5)}), first])
    assert (x.focus_run_id, x.editable_config, x.editable_config_is_snapshot) == ("r2", "/s/exp/config.yml", False)
