"""S4 approvals in the service: queue, decide once, run the action, and the over-budget retry."""

import asyncio

import pytest

from credit_mcp.service_api import ServiceError

pytestmark = pytest.mark.anyio


@pytest.fixture
def studio(svc):
    svc.studio = True  # approvals live in the studio process
    return svc


async def _plan(svc, hpc):
    cfg = hpc.write_config(hpc.home / "exp" / "config.yml", epochs=4, num_epoch=2)
    return await svc.plan_run("train", str(cfg), cluster="derecho", options={"chain": 2})


async def test_approve_runs_the_action_once(studio, hpc):
    plan = await _plan(studio, hpc)
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id}, requested_by="mcp")
    assert a["state"] == "pending" and a["host"] == "fake" and a["summary"]["plan"]["run_id"] == plan.run_id
    assert a["summary"]["title"].startswith("Submit 2 jobs")
    assert not [v for v, _ in hpc.calls if v == "submit"]  # nothing happens before a person decides
    assert [x["approval_id"] for x in await studio.list_approvals(["pending"])] == [a["approval_id"]]
    assert "pin" not in a["summary"]  # what must still hold at approval time stays inside the studio
    done = await studio.decide_approval(a["approval_id"], True)
    assert done["state"] == "done" and done["result"]["run_id"] == plan.run_id and done["decided_by"] == "studio"
    assert len([v for v, _ in hpc.calls if v == "submit"]) == 1
    with pytest.raises(ServiceError) as e:  # decided once
        await studio.decide_approval(a["approval_id"], True)
    assert e.value.code == "conflict"
    types = [ev.type for ev in (await studio.get_events(None, after=0)).events]
    assert {"approval.requested", "approval.decided", "approval.finished"} <= set(types)


async def test_reject_and_expire(studio, hpc):
    plan = await _plan(studio, hpc)
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})
    assert (await studio.decide_approval(a["approval_id"], False))["state"] == "rejected"
    assert not [v for v, _ in hpc.calls if v == "submit"]
    plan2 = await _plan(studio, hpc)
    c = await studio.request_approval("start_run", {"plan_id": plan2.plan_id})
    studio.studio_side.approvals[c["approval_id"]]["expires_at"] = 0
    assert (await studio.get_approval(c["approval_id"]))["state"] == "expired"
    with pytest.raises(ServiceError):
        await studio.decide_approval(c["approval_id"], True)


async def test_over_budget_reopens_for_typed_gpu_hours(studio, hpc):
    plan = await _plan(studio, hpc)
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})
    hpc.fail["submit"] = ("over_budget", "this plan is estimated at 8 GPU-hours, over the per-plan limit of 4",
                          {"kind": "per_plan", "estimate": 8.0, "limit": 4.0})
    # (the daily limit has no override, so that refusal fails the approval instead; see below)
    res = await studio.decide_approval(a["approval_id"], True)
    assert res["state"] == "pending" and res["error"]["code"] == "over_budget"  # back to the person
    hpc.fail.pop("submit")
    res = await studio.decide_approval(a["approval_id"], True, confirm_gpu_hours=8)
    assert res["state"] == "done"
    submit = [r for v, r in hpc.calls if v == "submit"][-1]
    assert submit["confirm_gpu_hours"] == 8.0


async def test_edit_preview_is_the_summary(studio, hpc):
    cfg = hpc.home / "c.yml"
    cfg.write_text("trainer:\n  num_epoch: 2\n")
    a = await studio.request_approval("edit_config", {"path": str(cfg), "host": None,
                                                   "ops": [{"op": "set", "path": "trainer.num_epoch", "value": 9}]})
    assert "+  num_epoch: 9" in a["summary"]["diff"] and cfg.read_text() == "trainer:\n  num_epoch: 2\n"
    assert (await studio.decide_approval(a["approval_id"], True))["state"] == "done"
    assert "num_epoch: 9" in cfg.read_text()


async def test_wait_sees_another_process_decide(studio, hpc):
    plan = await _plan(studio, hpc)
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})

    async def person():
        await asyncio.sleep(0.2)
        await studio.decide_approval(a["approval_id"], True)

    asyncio.create_task(person())
    got = await studio.wait_approval(a["approval_id"], timeout_s=5)
    assert got["state"] == "done"
    assert (await studio.wait_approval(a["approval_id"], timeout_s=0))["state"] == "done"


async def test_unknown_action_and_approval(studio):
    with pytest.raises(ServiceError) as e:
        await studio.request_approval("rm_rf", {})
    assert e.value.code == "bad_request"
    with pytest.raises(ServiceError) as e:
        await studio.get_approval("appr-nope")
    assert e.value.code == "not_found"


async def test_requests_are_checked_and_merged(studio, hpc):
    plan = await _plan(studio, hpc)
    with pytest.raises(ServiceError) as e:  # only the person types GPU-hours
        await studio.request_approval("start_run", {"plan_id": plan.plan_id, "confirm_gpu_hours": 1e9})
    assert e.value.code == "bad_request"
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})
    b = await studio.request_approval("start_run", {"plan_id": plan.plan_id})  # a retried tool call
    assert a["approval_id"] == b["approval_id"] and len(studio.studio_side.approvals) == 1


async def test_a_plan_changed_after_it_was_shown_is_not_submitted(studio, hpc):
    plan = await _plan(studio, hpc)
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})
    rec = studio.cache.get_plan(plan.plan_id)
    rec["plan"]["request"]["options"] = {**(rec["plan"]["request"].get("options") or {}), "gpus": 64}
    studio.cache.put_plan(plan.plan_id, rec["host"], rec["plan"], rec["expires_at"])  # tampered on disk
    res = await studio.decide_approval(a["approval_id"], True)
    assert res["state"] == "failed" and res["error"]["code"] == "conflict"
    assert not [v for v, _ in hpc.calls if v == "submit"]


async def test_an_edit_is_pinned_to_the_file_that_was_shown(studio, hpc):
    cfg = hpc.home / "c.yml"
    cfg.write_text("trainer:\n  num_epoch: 2\n")
    a = await studio.request_approval("edit_config", {"path": str(cfg),
                                                      "ops": [{"op": "set", "path": "trainer.num_epoch", "value": 9}]})
    cfg.write_text("trainer:\n  num_epoch: 3\n  extra: 1\n")  # changed before the person clicked
    res = await studio.decide_approval(a["approval_id"], True)
    assert res["state"] == "failed" and res["error"]["code"] == "conflict" and "num_epoch: 3" in cfg.read_text()


async def test_only_the_per_plan_refusal_waits_for_typed_gpu_hours(studio, hpc):
    plan = await _plan(studio, hpc)
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})
    hpc.fail["submit"] = ("over_budget", "this submit adds 8 GPU-hours to the 100 submitted in the last 24 hours, "
                                         "over the daily limit of 50 GPU-hours", {"kind": "per_day"})
    res = await studio.decide_approval(a["approval_id"], True)
    assert res["state"] == "failed" and res["error"]["code"] == "over_budget"


async def test_a_per_plan_refusal_is_known_by_its_kind_not_its_message(studio, hpc):
    plan = await _plan(studio, hpc)
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})
    hpc.fail["submit"] = ("over_budget", "over the per-plan limit of 4")  # no data.kind
    res = await studio.decide_approval(a["approval_id"], True)
    assert res["state"] == "failed"


async def test_plan_budget_has_no_limits_without_budgets(studio, hpc):
    # credit.remote's hello always reports a policy; with no budgets in remote.yaml it has no limits.
    b = (await _plan(studio, hpc)).budget
    assert b is not None and b.per_plan is None and b.per_day is None and not b.over_plan and not b.over_day


async def test_the_approval_card_carries_the_plans_budget(studio, hpc):
    hpc.policy = {"budgets": {"max_gpu_hours_per_plan": 4.0, "max_gpu_hours_per_day": 100.0},
                  "used_gpu_hours_24h": 10.0}
    plan = await _plan(studio, hpc)  # 2 jobs, 8 GPU-hours in the fake
    a = await studio.request_approval("start_run", {"plan_id": plan.plan_id})
    assert "budgets" not in a["summary"]
    assert a["summary"]["plan"]["budget"] == {"per_plan": 4.0, "per_day": 100.0, "used_24h": 10.0,
                                              "over_plan": True, "over_day": False}


async def test_a_non_studio_process_must_ask_the_studio(svc, hpc):
    plan = await _plan(svc, hpc)
    with pytest.raises(ServiceError) as e:  # no studio running
        await svc.request_approval("start_run", {"plan_id": plan.plan_id})
    assert e.value.code == "needs_studio"
    with pytest.raises(ServiceError) as e:
        await svc.decide_approval("appr-x", True)
    assert e.value.code == "approval_required"
