"""State mapping (remote-protocol.md "Run state"), detail strings, health flags and the tqdm fallback."""

import math

import pytest

from credit_mcp.core.health import cancel_cli

pytestmark = pytest.mark.anyio


async def snap_of(svc, rid):
    await svc.sync()
    return await svc.get_run(rid, max_age_s=None)


async def test_running_detail(svc, hpc):
    rid = hpc.create_run(jobs=2, epochs_total=4, epochs_per_job=2)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=4, step_s=60)
    hpc.clock.advance(1)
    s = await snap_of(svc, rid)
    assert s.state == "running"
    assert s.detail.startswith("Epoch 1 of 4 · job 1 of 2 · walltime 00:04 of 01:00")
    assert s.health == ["ok"]
    assert s.latest_epoch["epoch"] == 0 and s.best == {"epoch": 0, "metric": "valid_loss", "value": 1.1}
    assert s.last_checkpoint.epoch == 0
    assert s.jobs[1].state == "held"
    j = s.jobs[0]
    assert (j.walltime_used_s, j.walltime_limit_s) == (240, 3600)
    assert j.end_cause is None and not j.walltime_exceeded and s.jobs[1].end_cause is None


async def test_queued_held_on_dependency(svc, hpc):
    rid = hpc.create_run(jobs=2)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    hpc.stop_training(rid, 1, "epochs_per_job", 1)
    hpc.finish_job(rid, 1, 0, release_next=False)
    s = await snap_of(svc, rid)
    assert s.state == "queued"
    assert "job 2 of 2" in s.detail and "waiting on its dependency" in s.detail


async def test_failed_exit_code_with_removed_chain(svc, hpc):
    rid = hpc.create_run(jobs=4, epochs_total=8, epochs_per_job=2)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    hpc.finish_job(rid, 1, 0)
    hpc.start_job(rid, 2)
    hpc.error(rid, 2, "RuntimeError", "CUDA out of memory. Tried to allocate 2 GiB", "Traceback ...")
    hpc.finish_job(rid, 2, 1)
    s = await snap_of(svc, rid)
    assert s.state == "failed"
    assert s.detail == ("Failed · job 2 of 4: RuntimeError: CUDA out of memory. Tried to allocate 2 GiB · "
                        "last checkpoint after 1 epoch · jobs 3–4 removed (afterok)")
    assert s.error["exc_type"] == "RuntimeError" and s.stop_reason == "error"
    assert [j.end_cause for j in s.jobs] == [None, "exit code 1", "afterok dependency failed",
                                             "afterok dependency failed"]
    assert not any(j.walltime_exceeded for j in s.jobs)


async def test_walltime_kill_is_stopped(svc, hpc):
    rid = hpc.create_run(jobs=2)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    hpc.signal_job(rid, 1, "TERM", walltime=True)
    s = await snap_of(svc, rid)
    assert s.state == "stopped" and s.stop_reason == "walltime"
    assert "walltime exceeded (TERM)" in s.detail and "job 2 removed (afterok)" in s.detail
    assert "last checkpoint after 1 epoch" in s.detail
    j1, j2 = s.jobs
    assert j1.walltime_exceeded and j1.end_cause == "walltime exceeded (TERM)"
    # sync never asks the scheduler about a job with an exit marker, so qstat's walltime used isn't seen: the kill
    # is known from PBS's line in the job log, and the time used from the job's own start and exit markers
    assert j1.walltime_used_s == (j1.ended_at - j1.started_at).total_seconds() and j1.walltime_limit_s == 3600
    assert j1.walltime_used is not None and j1.walltime_used.count(":") == 2
    assert not j2.walltime_exceeded and j2.end_cause == "afterok dependency failed"


async def test_walltime_from_the_scheduler_alone(svc, hpc):
    # No exit marker: PBS's exit status -29 is the only sign (the job was killed before its script could write).
    rid = hpc.create_run(jobs=1)
    hpc.start_job(rid, 1)
    hpc.set_job(rid, 1, state="finished", raw_state="F", exit_status=-29, walltime_used="01:00:02")
    j = (await snap_of(svc, rid)).jobs[0]
    assert j.walltime_exceeded and j.end_cause == "walltime exceeded" and j.walltime_used_s == 3602


async def test_exit_marker_beats_stale_scheduler_state(svc, hpc):
    # Seen on real Casper: right after exit, qstat still says R while job.exited is already on disk.
    rid = hpc.create_run(jobs=1)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    hpc.finish_job(rid, 1, 0)
    hpc.set_job(rid, 1, state="running", raw_state="R", exit_status=None)
    s = await snap_of(svc, rid)
    assert s.jobs[0].state == "finished" and s.jobs[0].exit_status == 0


async def test_signal_exception_is_not_a_separate_error(svc, hpc):
    # On real Casper, a qdel/walltime TERM makes torchrun exit 1 with a SignalException traceback.
    rid = hpc.create_run(jobs=2)
    key = hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    hpc.append_log(rid, key, "Traceback (most recent call last):\n  File \"torchrun\"\n"
                             "torch.distributed.elastic.multiprocessing.api.SignalException: Process 1 got signal: 15\n")
    hpc.signal_job(rid, 1, "TERM", walltime=True)
    await snap_of(svc, rid)
    d = await svc.diagnose_run(rid)
    assert d.traceback_tail and "SignalException" in d.traceback_tail  # the log really was read
    assert not any("SignalException" in f.message for f in d.findings)
    wall = next(f for f in d.findings if f.where == "trainer.num_epoch" and "after 1 epoch" in f.message)
    assert wall.config_key == "trainer.num_epoch"


async def test_earlier_failed_job_is_mentioned(svc, hpc):
    rid = hpc.create_run(jobs=2)
    hpc.start_job(rid, 1)
    hpc.finish_job(rid, 1, 1)
    hpc.start_job(rid, 2)
    hpc.train_epoch(rid, 2, epoch=0, batches=2)
    hpc.finish_job(rid, 2, 0)
    await snap_of(svc, rid)
    d = await svc.diagnose_run(rid)
    assert any(f.where == "chain" and "exit 1" in f.message for f in d.findings)
    assert all(f.config_key is None for f in d.findings if f.where == "chain")  # no one key fixes these


async def test_chain_end_is_stopped_and_completion(svc, hpc):
    rid = hpc.create_run(jobs=1, epochs_total=4, epochs_per_job=2)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    hpc.train_epoch(rid, 1, epoch=1, batches=2)
    hpc.stop_training(rid, 1, "epochs_per_job", 1)
    hpc.finish_job(rid, 1, 0)
    s = await snap_of(svc, rid)
    assert s.state == "stopped" and s.detail == "Stopped after epoch 2 of 4 · chain ended; resume to continue"
    assert (s.epochs_left, s.chain_left) == (2, 1)
    assert s.jobs[0].end_cause is None and not s.jobs[0].walltime_exceeded

    rid2 = hpc.create_run(jobs=1, epochs_total=4, epochs_per_job=4)
    hpc.start_job(rid2, 1)
    hpc.train_epoch(rid2, 1, epoch=0, batches=2)
    hpc.stop_training(rid2, 1, "early_stop", 0)
    hpc.finish_job(rid2, 1, 0)
    s2 = await snap_of(svc, rid2)
    assert s2.state == "completed" and s2.detail == "Completed · early stop at epoch 1"


async def test_rollout_completed_and_cancelled(svc, hpc):
    rid = hpc.create_run(kind="rollout", jobs=1)
    hpc.start_job(rid, 1)
    hpc.finish_job(rid, 1, 0)
    assert (await snap_of(svc, rid)).state == "completed"
    rid2 = hpc.create_run(jobs=2)
    hpc.start_job(rid2, 1)
    await svc.sync()
    res = await svc.cancel_run(rid2)
    assert len(res.cancelled) == 2
    s = await svc.get_run(rid2, max_age_s=None)
    assert s.state == "cancelled" and s.detail.startswith("Cancelled")


async def test_rollout_progress(svc, hpc):
    """rollout.progress (remote-protocol.md) becomes RunSnapshot.rollout; the checkpoint's epoch comes from the train
    run that saved it when the event doesn't say."""
    train = hpc.create_run(jobs=1, epochs_total=2, epochs_per_job=2)
    hpc.start_job(train, 1)
    hpc.train_epoch(train, 1, epoch=0, batches=2)
    hpc.train_epoch(train, 1, epoch=1, batches=2)
    hpc.finish_job(train, 1, 0)
    ckpt = str(hpc.home / "runs" / train / "checkpoint.pt")
    rid = hpc.create_run(kind="rollout", jobs=1, save_loc=str(hpc.home / "runs" / train))
    hpc.start_job(rid, 1)
    hpc.clock.advance(5)
    rng = ("2020-01-01T00:00:00", "2020-01-03T00:00:00")
    hpc.rollout_progress(rid, 1, 0, 3, None, steps=40, init_range=rng, checkpoint=ckpt)
    hpc.train_epoch(train, 1, epoch=2, batches=1)  # a later save of the same file isn't the one it loaded
    files = hpc.rollout_forecast(rid, 1, "2020-01-01T00:00:00", 1, 3, init_range=rng, checkpoint=ckpt)
    assert len(files) == 3 and all(f.exists() for f in files)
    s = await snap_of(svc, rid)
    assert s.state == "running" and s.detail.startswith("Running · 1 of 3 inits written")
    r = s.rollout
    assert (r.inits_done, r.inits_total, r.last_init, r.steps_per_init) == (1, 3, "2020-01-01T00:00:00", 40)
    assert (r.first_init, r.last_init_planned) == rng
    assert r.checkpoint == ckpt and r.checkpoint_epoch == 1 and r.at is not None
    assert "steps written" in (await svc.get_logs(rid)).text
    for i, init in ((2, "2020-01-02T00:00:00"), (3, "2020-01-03T00:00:00")):
        hpc.rollout_forecast(rid, 1, init, i, 3, init_range=rng, checkpoint=ckpt)
    hpc.finish_job(rid, 1, 0)
    s = await snap_of(svc, rid)
    assert s.state == "completed" and s.detail == "Completed · 3 of 3 inits written"
    assert s.rollout.inits_done == 3 and s.rollout.last_init == "2020-01-03T00:00:00"
    assert (await svc.get_run(train, max_age_s=None)).rollout is None


async def test_unknown_when_nothing_started_and_gone(svc, hpc):
    rid = hpc.create_run(jobs=1)
    hpc.set_job(rid, 1, state="gone")
    s = await snap_of(svc, rid)
    assert s.state == "unknown" and "no longer knows" in s.detail


async def test_lost(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.emit(rid, hpc.job_of(rid, 1)["job_key"], "proc", "alive", {})
    hpc.clock.advance(400)
    hpc.emit(rid, None, "submit", "run.created", {"kind": "train", "created_by": "cli"})  # advance as_of via a write
    s = await snap_of(svc, rid)
    assert "lost" in s.health and "has not reported" in s.health_notes[0]


async def test_no_lost_without_process_started(svc, hpc):
    rid = hpc.create_run()
    jk = hpc.start_job(rid, 1, proc=False)
    hpc.emit(rid, jk, "proc", "alive", {})
    hpc.clock.advance(400)
    s = await snap_of(svc, rid)
    assert "lost" not in s.health


async def test_stalled(svc, hpc):
    rid = hpc.create_run()
    jk = hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=3, step_s=5)
    for _ in range(20):  # 20 minutes of heartbeats and no progress
        hpc.clock.advance(60)
        hpc.emit(rid, jk, "proc", "alive", {})
    s = await snap_of(svc, rid)
    assert "stalled" in s.health and "lost" not in s.health


async def test_diverging(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.write_csv(rid, [{"epoch": i, "train_loss": 1.0 - 0.1 * i, "valid_loss": 1.0 + 0.1 * i} for i in range(5)])
    s = await snap_of(svc, rid)
    assert "diverging" in s.health


async def test_walltime_risk(svc, hpc):
    rid = hpc.create_run(jobs=2, epochs_total=4, epochs_per_job=2, walltime="01:00:00")
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=10, step_s=300)  # 50 min per epoch
    hpc.clock.advance(60)
    hpc.emit(rid, hpc.job_of(rid, 1)["job_key"], "proc", "train.progress",
             {"epoch": 1, "batch": 1, "batches": 10, "loss": {"mean": 1.0}, "loss_epoch": 1.0, "lr": 1e-4})
    hpc.set_job(rid, 1, walltime_used="00:51:00")
    s = await snap_of(svc, rid)
    assert "walltime_risk" in s.health
    assert "trainer.num_epoch: 1" in " ".join(s.health_notes)


async def test_nan_from_stop_reason(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.stop_training(rid, 1, "nan", 3)
    hpc.finish_job(rid, 1, 0)
    s = await snap_of(svc, rid)
    assert "nan" in s.health and s.stop_reason == "nan"


async def test_tqdm_fallback_for_old_credit(svc, hpc):
    rid = hpc.create_run(jobs=1, epochs_total=4)
    hpc.start_job(rid, 1, proc=False)
    hpc.train_epoch(rid, 1, epoch=0, batches=10, proc=False)
    jk = hpc.job_of(rid, 1)["job_key"]
    hpc.append_log(rid, jk, "\rEpoch: 1 train_loss: 0.731000 lr: 0.000100000000:  40%|####  | 4/10 [00:04<00:06, 1.00it/s]")
    s = await snap_of(svc, rid)
    assert s.progress.source == "tqdm"
    assert (s.progress.epoch, s.progress.batch, s.progress.batches) == (1, 4, 10)
    assert s.progress.loss_epoch == pytest.approx(0.731) and s.progress.eta_epoch_s == 6
    assert s.detail.startswith("Epoch 2 of 4")
    hpc.finish_job(rid, 1, 0)
    s = await snap_of(svc, rid)
    assert s.state == "stopped"  # no train.stopped from old CREDIT: judged by the CSV (1 of 4 epochs)


async def test_partial_submit_error(svc, hpc):
    rid = hpc.create_run()
    svc.cache.kv_set(f"partial_submit:{rid}", {"errors": ["qsub: job 2 rejected"], "submitted": 1})
    s = await snap_of(svc, rid)
    assert s.error["code"] == "partial_submit"


async def test_epoch_tail_is_the_last_50_validation_losses(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    rows = [{"epoch": i, "train_loss": 1.0, "valid_loss": 2.0 - 0.01 * i} for i in range(60)]
    rows[55]["valid_loss"] = ""
    rows[57]["valid_loss"] = float("nan")
    hpc.write_csv(rid, rows)
    t = (await snap_of(svc, rid)).epoch_tail
    assert t.metric == "valid_loss" and t.epochs == list(range(10, 60)) and len(t.values) == 50
    assert t.values[0] == pytest.approx(1.9) and t.values[-1] == pytest.approx(1.41)
    assert t.values[45] is None and math.isnan(t.values[47])

    # A train.epoch row the CSV hasn't caught up with ends the tail, as it is latest_epoch.
    jk = hpc.job_of(rid, 1)["job_key"]
    hpc.emit(rid, jk, "proc", "train.epoch", {"epoch": 60, "row": {"epoch": 60, "valid_loss": 1.3}})
    s = await snap_of(svc, rid)
    assert s.latest_epoch["epoch"] == 60
    assert s.epoch_tail.epochs[0] == 11 and s.epoch_tail.epochs[-1] == 60 and s.epoch_tail.values[-1] == 1.3


async def test_epoch_tail_falls_back_to_another_validation_loss_and_skips_other_kinds(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.write_csv(rid, [{"epoch": 0, "train_loss": 1.0, "valid_loss": "", "valid_loss_ERA5": 0.7}])
    t = (await snap_of(svc, rid)).epoch_tail
    assert t.metric == "valid_loss_ERA5" and t.values == [0.7]

    rid2 = hpc.create_run()
    hpc.start_job(rid2, 1)
    hpc.write_csv(rid2, [{"epoch": 0, "train_loss": 1.0}])
    assert (await snap_of(svc, rid2)).epoch_tail is None
    roll = hpc.create_run(kind="rollout", jobs=1)
    hpc.start_job(roll, 1)
    assert (await snap_of(svc, roll)).epoch_tail is None


async def test_cli_actions(svc, hpc):
    # pbs, running with a held successor: cancel takes both, cancel_pending only the held one.
    rid = hpc.create_run(jobs=2, epochs_total=10, epochs_per_job=2, save_loc=str(hpc.home / "my exp"))
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    s = await snap_of(svc, rid)
    j1, j2 = (j.job_id for j in s.jobs)
    assert (s.epochs_left, s.chain_left) == (9, 5)
    a = s.cli_actions
    assert a.cancel == f"qdel {j1} {j2}" and a.cancel_pending == f"qdel {j2}"
    assert a.resume == f"credit submit --cluster derecho -c '{s.run_dir}/config.yml' --reload --chain 5"
    assert a.rollout == f"credit submit --cluster derecho -c '{hpc.home}/my exp/config.yml' --mode rollout"

    sl = hpc.create_run(jobs=2, scheduler="slurm")
    s = await snap_of(svc, sl)
    assert s.cli_actions.cancel == "scancel " + " ".join(j.job_id for j in s.jobs)

    loc = hpc.create_run(jobs=1, scheduler="local")
    s = await snap_of(svc, loc)
    pid = s.jobs[0].job_id.removeprefix("local-")
    assert s.cli_actions.cancel == f"kill -TERM -{pid}"
    res = await svc.cancel_run(loc)
    assert res.cli == f"kill -TERM -{pid}"
    s = await svc.get_run(loc, max_age_s=None)
    assert s.cli_actions.cancel is None and s.cli_actions.cancel_pending is None

    roll = hpc.create_run(kind="rollout", jobs=1)
    a = (await snap_of(svc, roll)).cli_actions
    assert a.resume is None and a.rollout is None and a.cancel


def test_cancel_cli_quotes_job_ids():
    assert cancel_cli("pbs", []) is None
    assert cancel_cli("pbs", ["1.desched1", "a b"]) == "qdel 1.desched1 'a b'"
    assert cancel_cli("slurm", ["7", "it's"]) == "scancel 7 'it'\"'\"'s'"
    assert cancel_cli("local", ["local-42"]) == "kill -TERM -42"
