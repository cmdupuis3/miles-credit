"""End to end against the real credit.remote with the `local` scheduler and a fake trainer emitting real events."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from credit_mcp.models import EditOp
from credit_mcp.service_api import ServiceError

from .conftest import make_config, make_service, pytestmark as _skip  # noqa: F401

pytestmark = [pytest.mark.anyio, _skip]


async def start_local(svc, cfg, **options):
    plan = await svc.plan_run("train", str(cfg), scheduler="local", options={"chain": 1, **options})
    assert plan.request["run_id"] == plan.run_id and plan.scripts_sha256
    snap = await svc.start_run(plan.plan_id, created_by="mcp")
    assert snap.run_id == plan.run_id
    return snap.run_id


async def wait_finished(svc, rid, timeout=90):
    res = await svc.wait_for_run(rid, until="finished", timeout_s=timeout)
    assert res.reason in ("matched", "finished"), res.snapshot.detail
    return res


def remote_events(run_dir: str) -> list[dict]:
    out = []
    for p in sorted(Path(run_dir, "events").glob("*.jsonl")):
        for off_line in p.read_text().splitlines():
            out.append({**json.loads(off_line), "file": p.name})
    return out


async def test_lifecycle(hpc_env):
    svc = make_service(hpc_env)
    async with svc:
        hello = await svc.describe_system()
        assert hello["protocol"] == 1 and hello["host_profile"]["name"] == "laptop"
        cfg = make_config(hpc_env)
        try:  # heavy verb: needs torch on the "HPC" side, which this venv doesn't have
            chk = await svc.check_config(str(cfg))
            assert chk.config is not None
        except ServiceError as e:
            assert e.code == "needs_dependency"
        rid = await start_local(svc, cfg)
        await wait_finished(svc, rid)
        await asyncio.sleep(2.2)  # the CSV is only read once it has settled for 2 s (remote-protocol.md "CSV rows")
        snap = await svc.get_run(rid, max_age_s=0)
        assert snap.state == "completed", snap.detail
        assert snap.detail == "Completed · 3 epochs"
        assert snap.latest_epoch["epoch"] in (2, 2.0) and snap.best["metric"] == "valid_loss"
        assert snap.last_checkpoint.epoch == 2
        assert snap.jobs[0].job_id.startswith("local-") and snap.jobs[0].exit_status == 0
        m = await svc.get_metrics(rid, columns=["epoch", "train_loss"], max_age_s=None)
        assert len(m.rows) == 3
        p = await svc.get_metrics(rid, source="progress", columns=["loss.mean", "lr"])
        assert p.t and p.fields["lr"]["max"][0] == pytest.approx(1e-4)
        logs = await svc.get_logs(rid, grep="^Epoch: 2")
        assert "5/5" in logs.text
        d = await svc.diagnose_run(rid)
        assert d.summary.startswith("completed")
        outs = await svc.list_outputs(rid)
        assert any(c.path.endswith("checkpoint.pt") for c in outs.checkpoints)


async def test_offline_gap_nothing_missing(hpc_env):
    """Sync, let the job run with no syncs, sync again: every event the job wrote is in the cache exactly once."""
    svc = make_service(hpc_env, FAKE_EPOCHS="4", FAKE_STEP_S="0.1")
    async with svc:
        cfg = make_config(hpc_env, epochs=4, num_epoch=4)
        rid = await start_local(svc, cfg)
        first = await svc.get_run(rid, max_age_s=0)
        assert first.state in ("queued", "running", "unknown", "completed")
        run_dir = svc.cache.run_row(rid)["ledger"]["run_dir"]
        # No syncs while the job runs.
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if any(e["type"] == "job.exited" for e in remote_events(run_dir)):
                break
            await asyncio.sleep(0.2)
        await asyncio.sleep(2.2)
        await svc.sync()
        snap = await svc.get_run(rid, max_age_s=None)
        assert snap.state == "completed", snap.detail
        remote = remote_events(run_dir)
        cached = [e for e in svc.cache.events_of(rid) if e["file"]]
        assert len({(e["file"], e["off"]) for e in cached}) == len(cached)  # no duplicates
        for typ in ("run.created", "job.submitted", "job.started", "process.started", "train.epoch",
                    "checkpoint.saved", "train.stopped", "job.exited"):
            assert sum(e["type"] == typ for e in remote) == sum(e["type"] == typ for e in cached), typ
        # Progress: the first sight used `latest`; everything after that cursor arrived.
        rp = [(e["data"]["epoch"], e["data"]["batch"]) for e in remote if e["type"] == "train.progress"]
        cp = [(e["data"]["epoch"], e["data"]["batch"]) for e in cached if e["type"] == "train.progress"]
        assert cp and cp == rp[len(rp) - len(cp):]
        _, rows = svc.cache.csv(rid)
        assert len(rows) == 4


async def test_follow_live_progress(hpc_env):
    svc = make_service(hpc_env, FAKE_EPOCHS="3", FAKE_STEP_S="0.3")
    svc.follow_kwargs = {"backoff_min_s": 0.1}
    async with svc:
        cfg = make_config(hpc_env)
        rid = await start_local(svc, cfg)
        got = []

        async def pump():
            async for ev in svc.subscribe([rid], types=["train.progress"]):
                got.append(ev)

        task = asyncio.create_task(pump())
        try:
            t0 = time.monotonic()
            while len(got) < 3 and time.monotonic() - t0 < 60:
                await asyncio.sleep(0.1)
            assert len(got) >= 3, (await svc.get_run(rid, max_age_s=None)).detail
            ch = svc.channels["laptop"]
            assert ch.frames >= 1 and rid in ch.active
            await wait_finished(svc, rid)
            t0 = time.monotonic()
            while ch.running and time.monotonic() - t0 < 30:  # the run is no longer running: channel closes
                await asyncio.sleep(0.1)
            assert not ch.running
        finally:
            task.cancel()


async def test_failure_is_diagnosed(hpc_env):
    svc = make_service(hpc_env, FAKE_FAIL="oom")
    async with svc:
        cfg = make_config(hpc_env)
        rid = await start_local(svc, cfg)
        await wait_finished(svc, rid)
        snap = await svc.get_run(rid, max_age_s=0)
        assert snap.state == "failed", snap.detail
        assert "RuntimeError: CUDA out of memory" in snap.detail
        d = await svc.diagnose_run(rid)
        assert any(f.where == "GPU memory" for f in d.findings)
        assert d.traceback_tail and "Traceback" in d.traceback_tail


async def test_cancel_and_resume(hpc_env):
    svc = make_service(hpc_env, FAKE_SLEEP="60")
    async with svc:
        cfg = make_config(hpc_env, epochs=6, num_epoch=3)
        rid = await start_local(svc, cfg)
        await svc.wait_for_run(rid, until="state_change", timeout_s=30)
        res = await svc.cancel_run(rid)
        assert res.cancelled
        snap = await svc.get_run(rid, max_age_s=0)
        assert snap.state == "cancelled"
        plan = await svc.resume_run(rid)
        assert plan.parent_run_id == rid and plan.request["options"]["resume_from"] == rid


async def test_config_tools(hpc_env):
    svc = make_service(hpc_env)
    async with svc:
        cfg = make_config(hpc_env)
        res = await svc.edit_config(str(cfg), [EditOp(op="set", path="trainer.num_epoch", value=1)], check=False)
        assert res.written and "# total" in cfg.read_text() and "num_epoch: 1" in cfg.read_text()
        ls = await svc.list_files(str(cfg.parent))
        assert "config.yml" in [e.name for e in ls.entries]


async def test_unconfigured_host_explains_setup(hpc_env):
    # No remote.yaml and no CREDIT_REMOTE_ALLOW: the real credit.remote serves nothing outside ledger runs.
    svc = make_service(hpc_env, CREDIT_REMOTE_ALLOW="")
    async with svc:
        await svc.describe_system()
        st = (await svc.connection_status())[0]
        assert "credit remote-setup" in (st.detail or "")
        cfg = make_config(hpc_env)
        with pytest.raises(ServiceError) as e:
            await svc.read_config(str(cfg))
        assert e.value.code == "forbidden_path" and "credit remote-setup" in (e.value.fix or "")
