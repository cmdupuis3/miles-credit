"""Faces against the real `credit_mcp.core.service.Service`, wired to core's in-process fake HPC."""

import json

import anyio
import pytest
from mcp.client import Client

from credit_mcp.faces.http_app import EventStream
from credit_mcp.faces.mcp_server import build_server

from .fakes import say_yes

try:
    from credit_mcp.core.fake import FakeHPC, FakeTransport
    from credit_mcp.core.service import Service
except ImportError as e:  # pragma: no cover - core not built yet
    pytest.skip(f"core service not importable: {e}", allow_module_level=True)

pytestmark = pytest.mark.anyio


@pytest.fixture
def hpc(tmp_path) -> FakeHPC:
    return FakeHPC(tmp_path / "hpc")


@pytest.fixture
async def svc(tmp_path, hpc, monkeypatch):
    monkeypatch.setenv("CREDIT_MCP_HOME", str(tmp_path / "mcp-home"))
    s = Service(home=tmp_path / "home", transports={"fake": FakeTransport("fake", hpc)}, clock=hpc.clock,
                auto_sync=False, owner=True)
    s.follow_interval_s = 0.05
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


def _running_run(hpc: FakeHPC) -> str:
    run_id = hpc.create_run(jobs=2, epochs_total=4, epochs_per_job=2)
    hpc.start_job(run_id, 1)
    hpc.train_epoch(run_id, 1, epoch=0)
    return run_id


async def test_list_and_get_run(svc, hpc) -> None:
    run_id = _running_run(hpc)
    async with Client(build_server(svc)) as c:
        r = await c.call_tool("list_runs", {"max_age_s": 0})
        assert not r.is_error, r.content[0].text
        assert run_id in {x["run_id"] for x in r.structured_content["runs"]}
        r = await c.call_tool("get_run", {"run_id": run_id, "max_age_s": 0})
        assert not r.is_error, r.content[0].text
        assert r.structured_content["state"] == "running"
        assert r.structured_content["as_of"] is not None
        assert all("start_run" not in n for n in r.structured_content["next"])
        res = await c.read_resource(f"credit://runs/{run_id}")
        assert json.loads(res.contents[0].text)["run_id"] == run_id


async def test_plan_then_start(svc, hpc) -> None:
    cfg = hpc.home / "exp" / "config.yml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(f"save_loc: {hpc.home / 'exp'}\ntrainer:\n  epochs: 4\n  num_epoch: 2\n")
    async with Client(build_server(svc), elicitation_callback=say_yes) as c:
        r = await c.call_tool("plan_run", {"kind": "train", "config": str(cfg), "cluster": "derecho",
                                           "options": {"chain": 2}})
        assert not r.is_error, r.content[0].text
        plan = r.structured_content
        assert len(plan["jobs"]) == 2 and plan["next"] == []
        r = await c.call_tool("start_run", {"plan_id": plan["plan_id"]})
        assert not r.is_error, r.content[0].text
        assert r.structured_content["run_id"] == plan["run_id"]
        assert r.structured_content["state"] == "queued"
        r = await c.call_tool("start_run", {"plan_id": plan["plan_id"]})
        assert r.is_error and r.structured_content["error"]["code"] == "plan_expired"


async def test_needs_login_from_core(svc, hpc) -> None:
    run_id = _running_run(hpc)
    await svc.sync()
    hpc.needs_login = True
    async with Client(build_server(svc), elicitation_callback=say_yes) as c:
        logs = await c.call_tool("get_run_logs", {"run_id": run_id})  # served from cache, marked stale
        assert not logs.is_error and logs.structured_content.get("stale") is True
        r = await c.call_tool("cancel_run", {"run_id": run_id})  # must reach HPC
    assert r.is_error, r.content[0].text
    err = r.structured_content["error"]
    assert err["code"] == "needs_login" and err["login_command"].startswith("ssh -o ControlMaster=yes")


async def test_sse_replay(svc, hpc) -> None:
    run_id = _running_run(hpc)
    await svc.sync()
    chunks: list[str] = []
    done = anyio.Event()

    async def receive():
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.body" and msg.get("body"):
            chunks.append(msg["body"].decode())

    scope = {"type": "http", "method": "GET", "path": "/events", "headers": [(b"last-event-id", b"0")],
             "query_string": f"runs={run_id}".encode()}
    async with anyio.create_task_group() as tg:
        tg.start_soon(EventStream(svc, keepalive_s=10), scope, receive, send)
        await anyio.sleep(0.3)
        done.set()
    events = []
    for block in "".join(chunks).split("\n\n"):
        lines = dict(ln.split(": ", 1) for ln in block.splitlines() if ": " in ln and not ln.startswith(":"))
        if "data" in lines:
            events.append((int(lines["id"]), json.loads(lines["data"])))
    assert events, "no events replayed"
    assert all(ev["run_id"] == run_id and ev["seq"] == seq for seq, ev in events)
    assert [s for s, _ in events] == sorted({s for s, _ in events})  # increasing, no duplicates
    assert "run.created" in {ev["type"] for _, ev in events}
