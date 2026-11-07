"""Follow channel: open on demand, frames into the cache, reconnect without gaps, dead-stream detection."""

import asyncio
import contextlib
import time

import pytest

from credit_mcp.core.fake import FakeTransport
from credit_mcp.core.service import Service

pytestmark = pytest.mark.anyio

FAST = dict(dead_after_s=1.0, backoff_min_s=0.05, backoff_max_s=0.2)


async def until(pred, timeout=10.0):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


@contextlib.asynccontextmanager
async def consuming(svc, run_ids, types=None):
    got = []
    agen = svc.subscribe(run_ids, types=types)

    async def pump():
        async for ev in agen:
            got.append(ev)

    task = asyncio.create_task(pump())
    try:
        yield got
    finally:
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        await agen.aclose()


async def test_follow_streams_events_and_closes_when_unused(svc, hpc):
    svc.follow_kwargs = FAST
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    async with consuming(svc, [rid], ["train.progress"]) as got:
        await until(lambda: "fake" in svc.channels and svc.channels["fake"].status == "connected")
        ch = svc.channels["fake"]
        hpc.train_epoch(rid, 1, epoch=0, batches=5, step_s=1)
        await until(lambda: len(got) == 5)
        assert [e.data["batch"] for e in got] == [1, 2, 3, 4, 5]
        snap = await svc.get_run(rid, max_age_s=0)  # fresh because followed: no sync needed
        assert snap.progress.batch == 5
    await until(lambda: not ch.running)
    assert ch.status == "closed" and hpc.streams == []
    statuses = [e.data["status"] for e in (await svc.get_events(types=["connection.changed"])).events]
    assert "connected" in statuses and statuses[-1] == "closed"


async def test_subscribe_all_never_opens_follow(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    async with consuming(svc, None):
        await asyncio.sleep(0.2)
        assert svc.channels == {}


async def test_reconnect_after_drop_has_no_gaps_or_duplicates(svc, hpc):
    svc.follow_kwargs = FAST
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    async with consuming(svc, [rid], ["train.progress"]) as got:
        await until(lambda: "fake" in svc.channels and svc.channels["fake"].status == "connected")
        ch = svc.channels["fake"]
        hpc.train_epoch(rid, 1, epoch=0, batches=3, step_s=1)
        await until(lambda: len(got) == 3)
        hpc.drop_streams()
        hpc.train_epoch(rid, 1, epoch=1, batches=4, step_s=1)  # written while disconnected
        await until(lambda: ch.opens >= 2 and ch.status == "connected")
        hpc.train_epoch(rid, 1, epoch=2, batches=2, step_s=1)
        await until(lambda: len(got) == 9)
        await asyncio.sleep(0.2)
        keys = [(e.data["epoch"], e.data["batch"]) for e in got]
        assert len(keys) == len(set(keys)) == 9
        assert svc.cache.count_events(rid, "train.progress") == 9


async def test_dead_stream_is_detected_and_reopened(svc, hpc):
    svc.follow_kwargs = FAST
    hpc.ping_s = 1000
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    async with consuming(svc, [rid]):
        await until(lambda: "fake" in svc.channels and svc.channels["fake"].status == "connected")
        ch = svc.channels["fake"]
        hpc.stall_streams()
        await until(lambda: ch.opens >= 2, timeout=5)
        statuses = [e.data["status"] for e in (await svc.get_events(types=["connection.changed"])).events]
        assert "reconnecting" in statuses


async def test_follow_starts_when_run_starts_running(svc, hpc):
    svc.follow_kwargs = FAST
    rid = hpc.create_run()
    await svc.sync()
    async with consuming(svc, [rid]):
        await asyncio.sleep(0.1)
        assert "fake" not in svc.channels or not svc.channels["fake"].running
        hpc.start_job(rid, 1)
        await svc.sync()
        await until(lambda: "fake" in svc.channels and rid in svc.channels["fake"].active)


async def test_needs_login_status_then_recovery(svc, hpc):
    svc.follow_kwargs = FAST
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    hpc.needs_login = True
    async with consuming(svc, [rid]):
        await until(lambda: "fake" in svc.channels and svc.channels["fake"].status == "needs_login")
        hpc.needs_login = False
        await until(lambda: svc.channels["fake"].status == "connected")


async def test_batch_coalesces_snapshot_refresh(svc, hpc, monkeypatch):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    from credit_mcp.core.follow import FollowChannel

    ch = FollowChannel("fake", svc.remotes["fake"], svc.engine)
    ch.active = {rid}
    calls = []
    monkeypatch.setattr(svc.engine, "refresh_snapshot", lambda r: calls.append(r))
    frames = []
    cur = svc.cache.get_cursor(rid)
    for b in range(3):
        hpc.emit(rid, hpc.job_of(rid, 1)["job_key"], "proc", "alive", {})
        d = hpc.delta(rid, cur)
        cur = d["cursor"]
        frames.append({"type": "frame", "ts": hpc.now(), "runs": {rid: d}})
    assert ch._apply_batch(frames) is None
    assert calls == [rid]
    assert svc.cache.count_events(rid, "alive") == 3


async def test_only_owner_follows(tmp_path, hpc):
    a = Service(home=tmp_path / "shared", transports={"fake": FakeTransport("fake", hpc)}, auto_sync=False)
    b = Service(home=tmp_path / "shared", transports={"fake": FakeTransport("fake", hpc)}, auto_sync=False)
    await a.start()
    await b.start()
    try:
        assert a.is_owner and not b.is_owner
        rid = hpc.create_run()
        hpc.start_job(rid, 1)
        await b.sync()
        async with consuming(b, [rid]):
            await asyncio.sleep(0.2)
            assert b.channels == {}
        # Events written by one process reach the other's subscribers by polling the shared cache.
        async with consuming(b, [rid], ["train.epoch"]) as got:
            hpc.train_epoch(rid, 1, epoch=0, batches=1)
            await a.sync()
            await until(lambda: len(got) == 1)
    finally:
        await b.stop()
        await a.stop()
