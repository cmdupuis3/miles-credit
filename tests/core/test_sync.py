"""Sync engine against the protocol-faithful fake: idempotence, cursors, offline staleness, paging, sites."""

import pytest

from credit_mcp.core.fake import FakeHPC, FakeTransport
from credit_mcp.core.service import Service
from credit_mcp.service_api import ServiceError

pytestmark = pytest.mark.anyio


def event_count(svc, run_id, typ=None):
    return svc.cache.count_events(run_id, typ)


async def test_discovers_runs_and_derives_queued(svc, hpc):
    rid = hpc.create_run(jobs=2)
    hpc.set_job(rid, 1, estimated_start="2026-10-30T18:00:00.000Z")
    reports = await svc.sync()
    assert reports[0].new_runs == 1 and not reports[0].errors
    snap = await svc.get_run(rid)
    assert snap.state == "queued"
    assert "est. start 2026-10-30 18:00 UTC" in snap.detail and "job 1 of 2" in snap.detail
    types = [e.type for e in (await svc.get_events()).events]
    assert "run.added" in types and "sync.completed" in types and "run.updated" in types


async def test_sync_is_idempotent(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0)
    await svc.sync()
    n = event_count(svc, rid)
    # Re-apply the same deltas (as if a sync were retried after a crash before the cursor was stored).
    cur = None
    delta = hpc.delta(rid, cur, progress="all")
    svc.engine.apply_delta("fake", rid, delta, hpc.now(), source="sync")
    svc.engine.apply_delta("fake", rid, delta, hpc.now(), source="sync")
    await svc.sync()
    remote_events = [e for e in svc.cache.events_of(rid) if e["file"]]
    keys = [(e["file"], e["off"]) for e in remote_events]
    assert len(keys) == len(set(keys))
    assert event_count(svc, rid, "train.epoch") == 1
    assert n > 0


async def test_cursor_resume_only_new_lines(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    before = svc.cache.get_cursor(rid)
    hpc.train_epoch(rid, 1, epoch=0, batches=3)
    hpc.calls.clear()
    await svc.sync()
    req = [r for v, r in hpc.calls if v == "sync"][-1]
    assert req["runs"][rid]["events"] == before["events"]  # resumed from the stored cursor
    assert req["progress"] == "all"
    assert event_count(svc, rid, "train.progress") == 3


async def test_first_sight_uses_latest_progress(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=20)
    await svc.sync()
    assert [r["progress"] for v, r in hpc.calls if v == "sync"] == ["latest"]
    assert event_count(svc, rid, "train.progress") == 1  # only the last one
    snap = await svc.get_run(rid, max_age_s=None)
    assert snap.progress.batch == 20 and snap.progress.source == "events"


async def test_partial_line_not_consumed(svc, hpc):
    rid = hpc.create_run()
    jk = hpc.start_job(rid, 1)
    await svc.sync()
    hpc.write_partial(rid, jk, "proc", '{"v": 1, "ts": "2026-10-30T12:00:01.000Z", "type": "al')
    await svc.sync()
    hpc.write_partial(rid, jk, "proc", 'ive", "src": {}, "data": {}}\n')
    await svc.sync()
    assert event_count(svc, rid, "alive") == 1


async def test_more_paging(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    hpc.max_bytes_default = 600
    hpc.train_epoch(rid, 1, epoch=0, batches=12)
    await svc.sync()
    assert event_count(svc, rid, "train.progress") == 12
    assert len([1 for v, r in hpc.calls if v == "sync"]) > 3


async def test_offline_returns_stale_without_raising(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    hpc.online = False
    snap = await svc.get_run(rid, max_age_s=0)
    assert snap.stale is True and snap.state == "running"
    runs = await svc.list_runs(max_age_s=0)
    assert runs and all(r.stale for r in runs)
    rep = await svc.sync()
    assert rep[0].errors and rep[0].errors[0].startswith("unreachable")
    with pytest.raises(ServiceError) as e:
        await svc.cancel_run(rid)
    assert e.value.code == "unreachable"
    hpc.online = True
    snap = await svc.get_run(rid, max_age_s=0)
    assert snap.stale is False


async def test_needs_login_carries_login_command(svc, hpc):
    hpc.needs_login = True
    with pytest.raises(ServiceError) as e:
        await svc.plan_run("train", str(hpc.home / "c.yml"))
    assert e.value.code == "needs_login"
    assert e.value.data["host"] == "fake" and "ControlMaster=yes" in e.value.data["login_command"]
    assert e.value.fix == e.value.data["login_command"]


async def test_max_age_serves_cache(svc, hpc):
    rid = hpc.create_run()
    await svc.sync()
    hpc.calls.clear()
    await svc.get_run(rid, max_age_s=3600)
    assert not [v for v, _ in hpc.calls if v == "sync"]
    await svc.get_run(rid, max_age_s=0)
    assert [v for v, _ in hpc.calls if v == "sync"]


async def test_offline_gap_nothing_missing(svc, hpc):
    """Sync, run for 'days' with no syncs, sync again: every event is there exactly once."""
    rid = hpc.create_run(jobs=3, epochs_total=6, epochs_per_job=2)
    await svc.sync()
    for job in (1, 2, 3):
        hpc.start_job(rid, job)
        for ep in range((job - 1) * 2, job * 2):
            hpc.train_epoch(rid, job, epoch=ep, batches=5, step_s=3600)
        if job == 3:
            hpc.stop_training(rid, job, "completed", 5)
        hpc.finish_job(rid, job, 0)
    await svc.sync()
    assert event_count(svc, rid, "train.epoch") == 6
    assert event_count(svc, rid, "checkpoint.saved") == 6
    assert event_count(svc, rid, "job.exited") == 3
    cols, rows = svc.cache.csv(rid)
    assert len(rows) == 6 and "train_loss" in cols
    snap = await svc.get_run(rid, max_age_s=None)
    assert snap.state == "completed" and snap.detail == "Completed · 6 epochs"


async def test_csv_reset_is_applied_once(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.write_csv(rid, [{"epoch": i, "train_loss": 1.0} for i in range(4)])
    await svc.sync()
    hpc.write_csv(rid, [{"epoch": 0, "train_loss": 2.0}])
    await svc.sync()
    assert svc.cache.csv(rid)[1] == [[0.0, 0.0, 2.0]]
    resets = [e for e in svc.cache.events_of(rid, ["csv.rows"]) if e["data"]["reset"]]
    await svc.sync()
    assert len([e for e in svc.cache.events_of(rid, ["csv.rows"]) if e["data"]["reset"]]) == len(resets)


async def test_nan_strings_survive(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, train_loss=float("nan"))
    await svc.sync()
    hpc.train_epoch(rid, 1, epoch=1, train_loss=float("nan"))
    await svc.sync()
    snap = await svc.get_run(rid, max_age_s=None)
    assert "nan" in snap.health
    assert '"NaN"' in snap.model_dump_json() or "NaN" in snap.model_dump_json()


async def test_site_shares_ledger(tmp_path):
    hpc = FakeHPC(tmp_path / "hpc")
    svc = Service(home=tmp_path / "home", owner=True, auto_sync=False, clock=hpc.clock,
                  transports={"casper": FakeTransport("casper", hpc), "derecho": FakeTransport("derecho", hpc)})
    await svc.start()
    try:
        rid = hpc.create_run()
        await svc.sync()
        assert svc.engine.sites.members("casper") == ["casper", "derecho"]
        assert svc.cache.run_row(rid)["host"] == "casper"
        assert len(svc.cache.run_ids()) == 1
        hpc.calls.clear()
        await svc.sync(host="derecho")
        req = [r for v, r in hpc.calls if v == "sync"][-1]
        assert req["ledger_offset"] > 0 and rid in req["runs"]
    finally:
        await svc.stop()


async def test_removed_runs_disappear(svc, hpc):
    rid = hpc.create_run()
    await svc.sync()
    with open(hpc.ledger, "a") as f:
        f.write('{"v": 1, "run_id": "%s", "removed": true}\n' % rid)
    await svc.sync()
    assert rid not in [r.run_id for r in await svc.list_runs(max_age_s=None)]
    with pytest.raises(ServiceError) as e:
        await svc.get_run(rid)
    assert e.value.code == "unknown_run"
