"""Service methods end to end over the fake: planner, configs, waits, metrics, logs, diagnose."""

import asyncio
import time

import pytest

from credit_mcp.core.service import Service
from credit_mcp.models import EditOp
from credit_mcp.service_api import ServiceAPI, ServiceError

pytestmark = pytest.mark.anyio


def test_implements_protocol(tmp_path):
    assert isinstance(Service(home=tmp_path), ServiceAPI)


async def test_hosts_and_status(svc, hpc):
    assert [h.name for h in svc.hosts()] == ["fake"] and svc.default_host() == "fake"
    st = await svc.connection_status()
    assert st[0].state == "connected"
    sysinfo = await svc.describe_system()
    assert sysinfo["user"] == "fakeuser" and sysinfo["host_profile"]["name"] == "fake"
    with pytest.raises(ServiceError) as e:
        await svc.describe_system("nope")
    assert e.value.code == "unknown_host"


async def test_no_hosts_configured(tmp_path):
    s = Service(home=tmp_path / "empty", auto_sync=False, owner=True)
    await s.start()
    try:
        assert s.hosts() == []
        with pytest.raises(ServiceError) as e:
            s.default_host()
        assert e.value.code == "unknown_host"
    finally:
        await s.stop()


async def test_plan_start_ttl_and_idempotent_submit(svc, hpc):
    cfg = hpc.home / "exp" / "config.yml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(f"save_loc: {hpc.home / 'exp'}\ntrainer:\n  epochs: 4\n  num_epoch: 2\n")
    plan = await svc.plan_run("train", str(cfg), options={"chain": 2, "created_by": "gui"})
    assert plan.plan_id.startswith("plan-") and len(plan.plan_id) == 17
    assert plan.request["run_id"] == plan.run_id and len(plan.scripts_sha256) == 2
    assert "created_by" not in plan.request["options"]
    snap = await svc.start_run(plan.plan_id)
    assert snap.run_id == plan.run_id and snap.state == "queued" and len(snap.jobs) == 2
    submit = [r for v, r in hpc.calls if v == "submit"][-1]
    assert set(submit) == {"request", "scripts_sha256", "config_sha256", "created_by"}
    with pytest.raises(ServiceError) as e:  # single use
        await svc.start_run(plan.plan_id)
    assert e.value.code == "plan_expired"
    # A retried submit (plan stored again) is idempotent on HPC.
    svc.cache.put_plan("plan-aaaaaaaaaaaa", "fake", hpc.v_plan(plan.request)["plan"], 4e9)
    again = await svc.start_run("plan-aaaaaaaaaaaa")
    assert again.run_id == plan.run_id and any("already" in n for n in again.health_notes)


async def test_plan_expiry_and_conflict(svc, hpc):
    cfg = hpc.home / "c.yml"
    cfg.write_text("trainer:\n  epochs: 2\n  num_epoch: 1\n")
    svc.planner.ttl_s = -1
    plan = await svc.plan_run("train", str(cfg))
    with pytest.raises(ServiceError) as e:
        await svc.start_run(plan.plan_id)
    assert e.value.code == "plan_expired"
    svc.planner.ttl_s = 600
    plan = await svc.plan_run("train", str(cfg))
    cfg.write_text("trainer:\n  epochs: 3\n")
    with pytest.raises(ServiceError) as e:
        await svc.start_run(plan.plan_id)
    assert e.value.code == "conflict"


async def test_resume_run(svc, hpc):
    rid = hpc.create_run(jobs=1, epochs_total=4, epochs_per_job=2)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=1)
    hpc.stop_training(rid, 1, "epochs_per_job", 0)
    hpc.finish_job(rid, 1, 0)
    await svc.sync()
    plan = await svc.resume_run(rid, {"walltime": "02:00:00"})
    req = [r for v, r in hpc.calls if v == "plan"][-1]
    assert req["options"]["resume_from"] == rid and req["options"]["walltime"] == "02:00:00"
    assert req["config"].endswith(f"{rid}/config.yml")
    assert plan.parent_run_id == rid
    snap = await svc.start_run(plan.plan_id)
    assert snap.parent_run_id == rid


async def test_edit_write_create_copy(svc, hpc):
    p = hpc.home / "cfg.yml"
    p.write_text("# top\ntrainer:\n  num_epoch: 5  # per job\n")
    ct = await svc.read_config(str(p))
    res = await svc.edit_config(str(p), [EditOp(op="set", path="trainer.num_epoch", value=7)])
    assert res.written and "+  num_epoch: 7  # per job" in res.diff and res.check is not None
    assert p.read_text() == "# top\ntrainer:\n  num_epoch: 7  # per job\n"
    with pytest.raises(ServiceError) as e:
        await svc.edit_config(str(p), [EditOp(op="set", path="a", value=1)], if_sha256=ct.sha256)
    assert e.value.code == "conflict"
    dry = await svc.edit_config(str(p), [EditOp(op="delete", path="trainer.num_epoch")], write=False)
    assert not dry.written and "num_epoch" in p.read_text()
    w = await svc.write_config(str(hpc.home / "new.yml"), "a: 1\n", check=False)
    assert w.written and w.diff.startswith("--- a")
    c = await svc.create_config(str(hpc.home / "made.yml"), {"trainer": {"epochs": 3}})
    assert c.written and (hpc.home / "made.yml").exists()
    with pytest.raises(ServiceError) as e:
        await svc.create_config(str(hpc.home / "made.yml"), {"x": 1})
    assert e.value.code == "conflict"
    assert await svc.list_examples() == ["smoke"]
    assert "smoke example" in await svc.read_example("smoke")
    t = await svc.copy_template("smoke", str(hpc.home / "smoke.yml"))
    assert t.written and "# total" in (hpc.home / "smoke.yml").read_text()
    with pytest.raises(ServiceError) as e:
        await svc.convert_config(str(p))
    assert e.value.code == "unsupported"


async def test_learn_verbs_cached_offline(svc, hpc):
    comps = await svc.list_components()
    assert "models" in comps["kinds"]
    assert (await svc.describe_component("models", "wxformer"))["key"] == "wxformer"
    assert await svc.list_docs() == ["quickstart", "training"]
    hpc.online = False
    assert await svc.list_docs() == ["quickstart", "training"]  # from cache
    with pytest.raises(ServiceError):
        await svc.read_doc("training")  # never fetched


async def test_wait_for_run(svc, hpc):
    svc.wait_sync_every_s = 0.1
    rid = hpc.create_run()
    await svc.sync()
    progress = []

    async def cb(p, total, msg):
        progress.append((p, total, msg))

    async def later():
        await asyncio.sleep(0.3)
        hpc.start_job(rid, 1)

    asyncio.create_task(later())
    res = await svc.wait_for_run(rid, until="state_change", timeout_s=5, progress=cb)
    assert res.reason == "matched" and res.snapshot.state == "running"
    assert progress and progress[0][1] == 5
    assert any(e.type == "run.updated" for e in res.events)
    res2 = await svc.wait_for_run(rid, until="epoch", timeout_s=0.3, after=res.next_after)
    assert res2.reason == "timeout"
    hpc.train_epoch(rid, 1, epoch=0, batches=1)
    res3 = await svc.wait_for_run(rid, until="epoch", timeout_s=5, after=res.next_after)
    assert res3.reason == "matched"
    hpc.stop_training(rid, 1, "completed", 0)
    hpc.finish_job(rid, 1, 0)
    res4 = await svc.wait_for_run(rid, until="checkpoint", timeout_s=5, after=res3.next_after)
    assert res4.reason == "finished" and res4.snapshot.state == "completed"


async def test_finished_runs_are_as_current_as_the_last_sync(svc, hpc):
    # Trial S2: list_runs(max_age_s=0) synced, yet reported finished runs "as of" their last change days earlier.
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.stop_training(rid, 1, "completed", 0)
    hpc.finish_job(rid, 1, 0)
    first = next(r for r in await svc.list_runs(max_age_s=0) if r.run_id == rid)
    assert first.state == "completed" and first.as_of is not None
    await asyncio.sleep(0.05)
    await svc.sync()
    again = next(r for r in await svc.list_runs(max_age_s=None) if r.run_id == rid)
    assert again.as_of > first.as_of and not again.stale


async def test_stored_finished_snapshots_settle_stale_job_views(svc, hpc):
    # Trial S2: snapshots saved before A4.1 showed a finished job as PBS's stale "running".
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.stop_training(rid, 1, "completed", 0)
    hpc.finish_job(rid, 1, 0)
    snap = next(r for r in await svc.list_runs(max_age_s=0) if r.run_id == rid)
    assert snap.state == "completed" and snap.jobs[0].ended_at is not None
    old = snap.model_dump(mode="json")
    old["jobs"][0]["state"] = "running"
    svc.cache.set_snapshot(rid, old)
    again = next(r for r in await svc.list_runs(max_age_s=None) if r.run_id == rid)
    assert again.jobs[0].state == "finished"


async def test_stored_finished_snapshots_without_a_new_field_are_derived_again(svc, hpc):
    # Amendment 9: a finished run isn't synced again, so a snapshot stored before epoch_tail existed would never
    # get one. list_runs derives it again from the cache and stores it.
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=2, valid_loss=0.9)
    hpc.stop_training(rid, 1, "completed", 0)
    hpc.finish_job(rid, 1, 0)
    snap = next(r for r in await svc.list_runs(max_age_s=0) if r.run_id == rid)
    old = snap.model_dump(mode="json")
    del old["epoch_tail"]
    svc.cache.set_snapshot(rid, old)
    again = next(r for r in await svc.list_runs(max_age_s=None) if r.run_id == rid)
    assert again.epoch_tail is not None and again.epoch_tail.values == [0.9]
    assert svc.cache.run_row(rid)["snapshot"]["epoch_tail"]["values"] == [0.9]


async def test_metrics_epoch_and_progress(svc, hpc):
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    hpc.train_epoch(rid, 1, epoch=0, batches=4)
    m = await svc.get_metrics(rid, columns=["epoch", "train_loss"], max_age_s=0)
    assert m.columns == ["epoch", "train_loss"] and m.rows == [[0.0, 1.0]]
    p = await svc.get_metrics(rid, source="progress", columns=["loss.mean", "lr"])
    assert p.fields["loss.mean"]["mean"] and len(p.t) == len(p.fields["lr"]["max"])
    n0 = len(p.t)
    hpc.train_epoch(rid, 1, epoch=1, batches=3)
    await svc.sync()
    hpc.fail["history"] = ("bad_request", "boom")
    with pytest.raises(ServiceError):
        await svc.get_metrics(rid, source="progress", columns=["loss.mean", "lr"])
    hpc.fail["history"] = ("internal", "crashed")  # a crashed verb degrades to cached data, marked stale
    assert (await svc.get_metrics(rid, source="progress", columns=["loss.mean", "lr"])).stale
    del hpc.fail["history"]
    hpc.online = False
    off = await svc.get_metrics(rid, source="progress", columns=["loss.mean", "lr"], max_age_s=0)
    assert off.stale and len(off.t) == n0 + 3  # cached history + newer cached events


async def test_logs_outputs_files(svc, hpc):
    rid = hpc.create_run()
    jk = hpc.start_job(rid, 1)
    hpc.append_log(rid, jk, "INFO start\nWARNING something\n")
    hpc.train_epoch(rid, 1, epoch=0, batches=2)
    await svc.sync()
    lg = await svc.get_logs(rid, grep="WARN")
    assert lg.text == "WARNING something\n" and lg.job_key == jk
    outs = await svc.list_outputs(rid)
    assert outs.checkpoints[0].path.endswith("checkpoint.pt")
    hpc.online = False
    lg2 = await svc.get_logs(rid)
    assert "INFO start" in lg2.text and lg2.stale is True
    assert (await svc.list_outputs(rid, max_age_s=0)).stale
    hpc.online = True
    listing = await svc.list_files(str(hpc.home))
    assert listing.entries
    f = await svc.read_file(str(hpc.home / "runs" / rid / "config.yml"))
    assert "trainer" in f["data"]
    with pytest.raises(ServiceError) as e:
        await svc.read_file("/etc/passwd")
    assert e.value.code == "forbidden_path"
    with pytest.raises(ServiceError) as e:
        await svc.render_fields(rid, ["VAR_2T"])
    assert e.value.code == "unsupported"


async def test_diagnose(svc, hpc):
    rid = hpc.create_run(jobs=3)
    jk = hpc.start_job(rid, 1)
    hpc.append_log(rid, jk, "Traceback (most recent call last):\n  File x\ntorch.OutOfMemoryError: CUDA out of memory. "
                            "Tried to allocate\n")
    hpc.error(rid, 1, "OutOfMemoryError", "CUDA out of memory. Tried to allocate")
    hpc.finish_job(rid, 1, 1)
    await svc.sync()
    d = await svc.diagnose_run(rid)
    wheres = [f.where for f in d.findings]
    assert "GPU memory" in wheres and "chain" in wheres
    assert d.traceback_tail.startswith("Traceback") and d.summary.startswith("failed")
    assert f"resume_run({rid})" in d.suggested_next


async def test_adopt(svc, hpc):
    sl = hpc.home / "old_run"
    sl.mkdir()
    snap = await svc.adopt_run(str(sl), name="old")
    assert snap.name == "old" and snap.state == "unknown"


async def test_a_hello_older_than_the_session_is_refetched(svc, hpc):
    """Trial S4: after the user updated miles-credit on Casper and reconnected, connection_status kept showing the
    old hello. The fake session is 60 s old, so a hello cached before that is refetched; a newer one is reused."""
    svc.cache.kv_set("hello:fake", {"system": "stale", "policy": {}})
    with svc.cache.tx() as c:
        c.execute("UPDATE kv SET updated_at=? WHERE key='hello:fake'", (time.time() - 3600,))
    n = len([v for v, _ in hpc.calls if v == "hello"])
    st = (await svc.connection_status())[0]
    assert st.remote["system"] != "stale" and len([v for v, _ in hpc.calls if v == "hello"]) == n + 1
    st = (await svc.connection_status())[0]  # fresh now: no second call
    assert len([v for v, _ in hpc.calls if v == "hello"]) == n + 1
