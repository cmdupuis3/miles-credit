"""The fake HPC runs the real credit.remote verbs; each FakeHPC keeps its own environment, policy and caches."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from credit_mcp.core.fake import FakeHPC

pytestmark = pytest.mark.anyio


async def test_two_hosts_keep_their_own_world(tmp_path):
    env = {k: os.environ.get(k) for k in ("CREDIT_HOME", "CREDIT_REMOTE_ALLOW", "CREDIT_PBS_BIN")}
    a, b = FakeHPC(tmp_path / "a"), FakeHPC(tmp_path / "b", hostname="casper-login1")
    a.policy = {"budgets": {"max_gpu_hours_per_plan": 4.0}}
    ra, rb = a.create_run(), b.create_run()
    ha, hb, sa, sb = await asyncio.gather(a.handle("hello", {}), b.handle("hello", {}), a.handle("sync", {}),
                                          b.handle("sync", {}))  # fmt: skip
    assert ha["result"]["credit_home"] == str(a.credit_home) and hb["result"]["credit_home"] == str(b.credit_home)
    assert ha["result"]["policy"]["budgets"]["max_gpu_hours_per_plan"] == 4.0
    assert hb["result"]["policy"]["budgets"]["max_gpu_hours_per_plan"] is None
    assert (ha["result"]["system"], hb["result"]["system"]) == ("local", "casper")
    assert list(sa["result"]["runs"]) == [ra] and list(sb["result"]["runs"]) == [rb]
    assert sa["result"]["as_of"] == a.now()  # the fake clock
    assert {k: os.environ.get(k) for k in env} == env  # nothing leaks out of a call


def test_threads_never_see_another_hosts_ledger(tmp_path):
    hpcs = [FakeHPC(tmp_path / f"h{i}") for i in range(3)]
    rids = [h.create_run() for h in hpcs]

    def runs_of(i: int) -> list[str]:
        return list(hpcs[i % 3].verb("sync", {"scheduler": False})["runs"])

    with ThreadPoolExecutor(6) as ex:
        seen = list(ex.map(runs_of, range(30)))
    assert all(s == [rids[i % 3]] for i, s in enumerate(seen))


def test_verbs_that_need_torch_are_marked_fake(tmp_path):
    from credit_mcp.core.fake import FAKED_VERBS, miles_credit

    h = FakeHPC(tmp_path / "h")
    real = miles_credit().remote.VERBS
    assert all(h.verbs[v] is not real[v] for v in FAKED_VERBS)
    assert all(h.verbs[v] is real[v] for v in real if v not in FAKED_VERBS)
