"""Regression tests for review round 1 (reproductions r1-r6) and the fixes that followed
(remote-protocol.md "Run state"; CONTRACTS "Sync and follow")."""

import asyncio
import json
import stat
import textwrap
import time

import pytest

from credit_mcp.core.fake import FakeTransport
from credit_mcp.core.service import Service
from credit_mcp.core.settings import HostProfile
from credit_mcp.core.transport import SSHTransport, TransportError
from credit_mcp.service_api import ServiceError

from .test_follow import FAST, until

pytestmark = pytest.mark.anyio


def site_offset(svc):
    return svc.cache.host_state(f"site:{svc.engine.sites.site_of('fake')}")["ledger_offset"]


# ---- 1. sync and follow overlap -------------------------------------------------------------------------------
async def test_sync_follow_overlap_no_duplicate_logs_or_csv(svc, hpc):
    svc.follow_kwargs = FAST
    rid = hpc.create_run()
    jk = hpc.start_job(rid, 1)
    hpc.append_log(rid, jk, "boot\n")
    await svc.sync()
    async with svc.hold_follow([rid]):
        await until(lambda: "fake" in svc.channels and svc.channels["fake"].status == "connected")
        hpc.append_log(rid, jk, "Traceback line\n")
        hpc.write_csv(rid, [{"epoch": 0, "train_loss": 1.0}])
        await svc.sync()
        await asyncio.sleep(0.4)  # follow delivers the same bytes too
        await svc.sync()
    text = svc.cache.log_tails(rid)[jk]["text"]
    assert text == "boot\nTraceback line\n"
    appended = [e["data"]["text"] for e in svc.cache.events_of(rid, ["log.appended"])]
    assert appended.count("Traceback line\n") == 1
    emitted = [r for e in svc.cache.events_of(rid, ["csv.rows"]) for r in e["data"]["rows"]]
    assert len(emitted) == 1


async def test_log_appends_carry_contiguous_offsets_and_the_read_knows_its_own(svc, hpc):
    rid = hpc.create_run()
    jk = hpc.start_job(rid, 1)
    hpc.append_log(rid, jk, "boot\n")
    await svc.sync()
    hpc.append_log(rid, jk, "epoch 0\n")
    await svc.sync()
    first, second = [e["data"] for e in svc.cache.events_of(rid, ["log.appended"])]
    assert first["start"] is None and first["offset"] == len(b"boot\n")  # the first read starts nothing
    assert second["start"] == first["offset"] and second["offset"] == len(b"boot\nepoch 0\n")
    assert second["path"] == first["path"] and second["path"].endswith(f"/{jk}.desched1.OU")  # PBS's -k eod name
    logs = await svc.get_logs(rid)
    assert logs.text == "boot\nepoch 0\n" and logs.offset == second["offset"]
    assert (await svc.get_logs(rid, grep="boot")).offset is None  # a filtered read isn't a cursor


# ---- 2. ledger_reset ------------------------------------------------------------------------------------------------
async def test_ledger_reset_moves_offset_back_and_keeps_history(svc, hpc):
    a = hpc.create_run()
    jk = hpc.start_job(a, 1)
    hpc.append_log(a, jk, "A-log\n")
    hpc.finish_job(a, 1, code=1)
    for _ in range(5):
        hpc.create_run()
    await svc.sync()
    await svc.sync()
    big = site_offset(svc)
    keep = [ln for ln in hpc.ledger.read_bytes().splitlines(keepends=True) if json.loads(ln)["run_id"] == a]
    hpc.ledger.write_bytes(b"".join(keep))
    await svc.sync()
    assert site_offset(svc) == len(hpc.ledger.read_bytes()) < big
    new = [hpc.create_run() for _ in range(8)]
    await svc.sync()
    assert all(svc.cache.run_row(r) is not None for r in new)
    assert svc.cache.log_tails(a)[jk]["text"] == "A-log\n"


# ---- 3. the ledger-reading call always uses progress: latest ---------------------------------------------------------
async def test_first_sight_latest_even_with_recent_runs(svc, hpc):
    a = hpc.create_run()
    hpc.start_job(a, 1)
    await svc.sync()
    await svc.sync()
    b = hpc.create_run()
    hpc.start_job(b, 1)
    hpc.train_epoch(b, 1, epoch=0, batches=50)
    hpc.calls.clear()
    await svc.sync()
    reqs = [r for v, r in hpc.calls if v == "sync"]
    assert reqs[0]["progress"] == "latest" and a not in reqs[0]["runs"]
    assert any(r["progress"] == "all" and a in r["runs"] for r in reqs[1:])
    assert svc.cache.count_events(b, "train.progress") == 1


# ---- 4. hung transports are killed as a process group ---------------------------------------------------------------
async def test_hung_ssh_child_is_killed(tmp_path):
    ssh = tmp_path / "ssh"
    ssh.write_text(textwrap.dedent("""\
        #!/bin/bash
        if [ "$1" = "-G" ]; then exit 0; fi
        sleep 30 &
        sleep 30
    """))
    ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)
    t = SSHTransport(HostProfile(name="h", transport="ssh", ssh="h", python="/p"), ssh_bin=str(ssh),
                     control_dir=tmp_path / "cm")
    t0 = time.monotonic()
    with pytest.raises(TransportError) as e:
        await t.call("hello", {}, timeout_s=0.5)
    assert e.value.kind == "timeout" and time.monotonic() - t0 < 5


# ---- 5. stale resets are ignored (CONTRACTS "Sync and follow") -------------------------------------------------------
async def test_stale_reset_ignored(svc):
    e = svc.engine
    rid = "r1"
    cols = ["epoch", "loss"]

    def cur(rows, off):
        return {"csv": {"rows": rows, "size": rows * 10, "mtime": float(rows), "header_sha": "h", "first_row_sha": "f"},
                "logs": {"5001": {"path": "/l", "off": off, "size": off}}, "events": {}}

    def d(rows, first, reset, text, off, rows_n, log_reset=False):
        return {"csv": {"columns": cols, "rows": rows, "first_row": first, "reset": reset},
                "logs": {"5001": {"path": "/l", "text": text, "offset": off, "reset": log_reset}},
                "cursor": cur(rows_n, off)}

    e.apply_delta("fake", rid, d([[i, 1.0] for i in range(12)], 0, True, "L0\n", 3, 12, True), None, "follow")
    e.apply_delta("fake", rid, d([[i, 1.0] for i in range(12, 20)], 12, False, "L1\nL2\n", 9, 20), None, "follow")
    # a sync that started before those frames lands late with the older reset
    e.apply_delta("fake", rid, d([[i, 1.0] for i in range(12)], 0, True, "L0\n", 3, 12, True), None, "sync",
                  req_cursor=cur(30, 50))
    e.apply_delta("fake", rid, d([[20, 1.0]], 20, False, "L3\n", 12, 21), None, "follow")
    assert [r[0] for r in svc.cache.csv(rid)[1]] == list(range(21))
    assert svc.cache.log_tails(rid)["5001"]["text"] == "L0\nL1\nL2\nL3\n"
    assert svc.cache.get_cursor(rid)["csv"]["rows"] == 21


# ---- 6. csv_pending resync and finalization (CONTRACTS "Sync and follow") -------------------------------------------
async def test_csv_pending_resync_and_finalization(svc, hpc):
    svc.csv_pending_resync_s = 0.1
    hpc.csv_settle_s = 3600  # the CSV is "still settling"
    rid = hpc.create_run(jobs=1, epochs_total=1, epochs_per_job=1)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=1)
    hpc.stop_training(rid, 1, "completed", 0)
    hpc.finish_job(rid, 1, 0)
    await svc.sync()
    assert svc.cache.csv(rid)[1] == [] and not svc.cache.run_row(rid)["finalized"]
    assert (await svc.get_run(rid, max_age_s=None)).state == "completed"
    hpc.csv_settle_s = 0
    await until(lambda: len(svc.cache.csv(rid)[1]) == 1, timeout=5)
    await until(lambda: svc.cache.run_row(rid)["finalized"] == 1, timeout=5)
    # A later run reusing the save_loc rewrites the CSV: the finished run's history must not change.
    hpc.write_csv(rid, [{"epoch": 0, "train_loss": 9.0}, {"epoch": 1, "train_loss": 9.0}])
    hpc.append_log(rid, hpc.job_of(rid, 1)["job_key"], "late\n")
    await svc.sync(run_ids=[rid])
    assert svc.cache.csv(rid)[1][0][2] == 1.0 and len(svc.cache.csv(rid)[1]) == 1
    assert "late" not in (svc.cache.log_tails(rid).get(hpc.job_of(rid, 1)["job_key"]) or {}).get("text", "")


# ---- 7. state derivation ----------------------------------------------------------------------------------------------
async def test_pending_cancel_does_not_preempt_running(svc, hpc):
    rid = hpc.create_run(jobs=2)
    hpc.start_job(rid, 1)
    await svc.sync()
    await svc.cancel_run(rid, scope="pending")
    s = await svc.get_run(rid, max_age_s=0)
    assert s.state == "running"
    hpc.finish_job(rid, 1, 0)
    s = await svc.get_run(rid, max_age_s=0)
    assert s.state == "cancelled"


async def test_job2_crash_before_sink_is_failed(svc, hpc):
    rid = hpc.create_run(jobs=2, epochs_total=4, epochs_per_job=2)
    hpc.start_job(rid, 1)
    hpc.train_epoch(rid, 1, epoch=0, batches=1)
    hpc.stop_training(rid, 1, "epochs_per_job", 0)
    hpc.finish_job(rid, 1, 0)
    hpc.start_job(rid, 2, proc=False)
    hpc.finish_job(rid, 2, 1)
    await svc.sync()
    s = await svc.get_run(rid, max_age_s=None)
    assert s.state == "failed" and "job 2 of 2" in s.detail and s.stop_reason == "exit 1"


async def test_resumed_parent_not_judged_by_csv(svc, hpc):
    parent = hpc.create_run(jobs=1, epochs_total=2, epochs_per_job=2)
    hpc.start_job(parent, 1, proc=False)
    hpc.train_epoch(parent, 1, epoch=0, batches=1, proc=False)
    hpc.train_epoch(parent, 1, epoch=1, batches=1, proc=False)
    hpc.finish_job(parent, 1, 0)
    await svc.sync()
    # the CSV rule (remote-protocol.md "Run state")
    assert (await svc.get_run(parent, max_age_s=None)).state == "completed"
    hpc.create_run(parent_run_id=parent)
    await svc.sync()
    s = await svc.get_run(parent, max_age_s=0)
    assert s.state == "stopped"  # a resumed parent (remote-protocol.md "Run state")


# ---- 9. smaller issues -------------------------------------------------------------------------------------------------
def test_login_command_keeps_alive(tmp_path):
    t = SSHTransport(HostProfile(name="h", transport="ssh", ssh="h", python="/p"), control_dir=tmp_path)
    cmd = t.login_command()
    assert "ServerAliveInterval=15" in cmd and "ServerAliveCountMax=3" in cmd and "ControlMaster=yes" in cmd


async def test_backoff_resets_after_healthy_session(svc, hpc):
    svc.follow_kwargs = {"dead_after_s": 2.0, "backoff_min_s": 0.05, "backoff_max_s": 10.0}
    rid = hpc.create_run()
    hpc.start_job(rid, 1)
    await svc.sync()
    hpc.needs_login = True
    async with svc.hold_follow([rid]):
        await until(lambda: "fake" in svc.channels and svc.channels["fake"].status == "needs_login")
        await asyncio.sleep(0.8)  # backoff grows: 0.05, 0.1, 0.2, 0.4, ...
        hpc.needs_login = False
        ch = svc.channels["fake"]
        await until(lambda: ch.status == "connected", timeout=10)
        opens = ch.opens
        await asyncio.sleep(0.2)
        hpc.drop_streams()
        t0 = time.monotonic()
        await until(lambda: ch.opens > opens, timeout=5)
        assert time.monotonic() - t0 < 0.6


async def test_non_owner_runs_no_background_sync(tmp_path, hpc):
    a = Service(home=tmp_path / "shared", transports={"fake": FakeTransport("fake", hpc)}, auto_sync=False)
    await a.start()
    b = Service(home=tmp_path / "shared", transports={"fake": FakeTransport("fake", hpc)}, auto_sync=True)
    await b.start()
    try:
        assert not b.is_owner
        rid = hpc.create_run()
        hpc.start_job(rid, 1)
        await b.sync()
        hpc.calls.clear()
        async with b.hold_follow([rid]):
            await asyncio.sleep(1.5)
        assert [v for v, _ in hpc.calls if v == "sync"] == [] and b.channels == {}
    finally:
        await b.stop()
        await a.stop()


async def test_internal_errors_fall_back_to_cache(svc, hpc):
    rid = hpc.create_run()
    jk = hpc.start_job(rid, 1)
    hpc.append_log(rid, jk, "hello log\n")
    hpc.train_epoch(rid, 1, epoch=0, batches=1)
    await svc.sync()
    await svc.list_outputs(rid)
    await svc.list_docs()
    for verb in ("logs", "outputs", "diagnose", "docs"):
        hpc.fail[verb] = ("internal", "crashed")
    lg = await svc.get_logs(rid)
    assert lg.stale and "hello log" in lg.text
    assert (await svc.list_outputs(rid, max_age_s=0)).stale
    assert await svc.list_docs() == ["quickstart", "training"]
    d = await svc.diagnose_run(rid)
    assert d.run_id == rid and "hello log" in (d.log_excerpt or "")
    assert not (await svc.get_run(rid, max_age_s=None)).stale  # a crashed verb isn't a host outage
    hpc.fail["logs"] = ("bad_request", "nope")
    with pytest.raises(ServiceError):
        await svc.get_logs(rid)


async def test_run_added_survives_failing_later_call(svc, hpc, monkeypatch):
    a = hpc.create_run()
    hpc.start_job(a, 1)
    await svc.sync()
    await svc.sync()
    b = hpc.create_run()
    t = svc.transports["fake"]
    orig = t.call
    n = {"sync": 0}

    async def flaky(verb, request, timeout_s=60):
        if verb == "sync":
            n["sync"] += 1
            if n["sync"] == 2:
                raise TransportError("unreachable", "link dropped")
        return await orig(verb, request, timeout_s)

    monkeypatch.setattr(t, "call", flaky)
    rep = await svc.sync()
    assert rep[0].errors
    added = [e["run_id"] for e in svc.cache.events_of(b, ["run.added"])]
    assert added == [b]


# ---- submit-side events (remote-protocol.md "Event types") and submit errors (CONTRACTS "Run state and health") ---
async def test_submit_failed_and_unconfirmed_intent_are_surfaced(svc, hpc):
    rid = hpc.create_run(jobs=1)
    hpc.emit(rid, None, "submit", "job.submitting", {"index": 2, "job_name": f"{rid}-2"})
    hpc.emit(rid, None, "submit", "job.submit_failed", {"index": 2, "error": "qsub: Job violates queue limits"})
    hpc.emit(rid, None, "submit", "job.submitting", {"index": 3, "job_name": f"{rid}-3"})
    await svc.sync()
    s = await svc.get_run(rid, max_age_s=None)
    assert s.error["code"] == "partial_submit" and s.error["index"] == 2 and "queue limits" in s.error["message"]
    assert not any("Job 3" in n for n in s.health_notes)  # intent still within the grace period
    hpc.clock.advance(600)
    hpc.emit(rid, None, "submit", "run.created", {"kind": "train", "created_by": "cli"})  # moves as_of
    s = await svc.get_run(rid, max_age_s=0)
    assert any(f"{rid}-3" in n for n in s.health_notes) and "some jobs failed to submit" in s.detail
    assert s.state == "queued"  # job 1 is still queued; the events don't break derivation


async def test_structured_submit_errors(svc, hpc, monkeypatch):
    cfg = hpc.write_config(hpc.home / "c.yml", epochs=4, num_epoch=2)
    plan = await svc.plan_run("train", str(cfg), cluster="derecho", options={"chain": 2})
    orig = hpc.verbs["submit"]

    def partial(req):
        out = orig(req)
        out["errors"] = ["qsub warning", {"code": "partial_submit", "index": 2, "job_name": f"{out['run_id']}-2",
                                          "message": "intent without job id"}]
        return out

    monkeypatch.setitem(hpc.verbs, "submit", partial)
    snap = await svc.start_run(plan.plan_id)
    assert snap.error["code"] == "partial_submit" and snap.error["index"] == 2
    assert snap.error["errors"] == ["qsub warning", "intent without job id"]
    d = await svc.diagnose_run(snap.run_id)
    assert any(f.where == "submit" for f in d.findings)


# ---- N1: submit timeout, uncertain submits, submit in progress ----------------------------------------------------
async def _plan(svc, hpc, chain=3):
    cfg = hpc.write_config(hpc.home / "sub.yml", epochs=6, num_epoch=2)
    return await svc.plan_run("train", str(cfg), cluster="derecho", options={"chain": chain})


async def test_submit_timeout_scales_with_jobs(svc, hpc, monkeypatch):
    plan = await _plan(svc, hpc, chain=3)
    t = svc.transports["fake"]
    orig, seen = t.call, {}

    async def spy(verb, request, timeout_s=60):
        seen[verb] = timeout_s
        return await orig(verb, request, timeout_s)

    monkeypatch.setattr(t, "call", spy)
    await svc.start_run(plan.plan_id)
    assert seen["submit"] == 60 + 130 * 3


async def test_uncertain_submit_is_checked_before_resubmitting(svc, hpc, monkeypatch):
    plan = await _plan(svc, hpc)
    t = svc.transports["fake"]
    orig = t.call

    async def lost_reply(verb, request, timeout_s=60):
        res = await orig(verb, request, timeout_s)
        if verb == "submit":  # it went through on the host, but the reply never arrived
            raise TransportError("timeout", "submit on fake timed out")
        return res

    monkeypatch.setattr(t, "call", lost_reply)
    with pytest.raises(ServiceError) as e:
        await svc.start_run(plan.plan_id)
    assert e.value.code == "unreachable" and e.value.data["run_id"] == plan.run_id
    monkeypatch.setattr(t, "call", orig)
    hpc.calls.clear()
    snap = await svc.start_run(plan.plan_id)
    assert snap.run_id == plan.run_id and any("already been submitted" in n for n in snap.health_notes)
    assert [v for v, _ in hpc.calls if v == "submit"] == []


async def test_submit_in_progress_conflict(svc, hpc):
    plan = await _plan(svc, hpc)
    hpc.fail["submit"] = ("conflict", f"submit in progress for {plan.run_id}")
    with pytest.raises(ServiceError) as e:
        await svc.start_run(plan.plan_id)
    assert e.value.code == "conflict" and "Wait a minute" in e.value.message
    assert e.value.data["run_id"] == plan.run_id


def test_cache_files_are_private(tmp_path):
    import stat

    from credit_mcp.core.cache import Cache

    home = tmp_path / "home"
    home.mkdir(mode=0o755)
    c = Cache(home / "cache.sqlite")
    with c.tx() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS t(x)")
    c2 = Cache(home / "cache.sqlite")  # reopening re-applies the modes
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    for p in home.glob("cache.sqlite*"):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, p
    c.conn.close()
    c2.conn.close()
