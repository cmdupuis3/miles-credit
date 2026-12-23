"""The bridge between agents and CREDIT Studio's GUI (CONTRACTS "Activity log and focus"; credit-gui DESIGN §5.10).

The real studio app and Service over the fake HPC, plus a second, non-studio Service that reaches it over HTTP with
the token, the way a stdio credit-mcp started by Claude does.
"""

from __future__ import annotations

import httpx2
import pytest

from credit_mcp.core.fake import FakeHPC, FakeTransport
from credit_mcp.core.service import Service
from credit_mcp.core.settings import ensure_token
from credit_mcp.faces.http_app import create_app
from credit_mcp.models import GuideStepIn
from credit_mcp.service_api import ServiceError

pytestmark = pytest.mark.anyio

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"


def asgi_client(app, timeout: float = 30.0) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE, timeout=timeout)


@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDIT_MCP_HOME", str(tmp_path / "home"))
    home = tmp_path / "home"
    token = ensure_token(home)
    hpc = FakeHPC(tmp_path / "hpc")
    studio = Service(home=home, transports={"fake": FakeTransport("fake", hpc)}, clock=hpc.clock, auto_sync=False,
                     owner=True)  # fmt: skip
    app = create_app(studio, token, port=PORT, home=home)
    stdio = Service(home=home, transports={"fake": FakeTransport("fake", hpc)}, clock=hpc.clock, auto_sync=False,
                    owner=False, studio_client_factory=lambda timeout: asgi_client(app, timeout))  # fmt: skip
    async with app.router.lifespan_context(app), asgi_client(app) as browser, asgi_client(app) as agent, stdio:
        r = await browser.get(f"/login?t={app.state.login_codes.issue()}")
        assert r.status_code == 200
        agent.headers["Authorization"] = f"Bearer {token}"
        yield {"hpc": hpc, "studio": studio, "stdio": stdio, "browser": browser, "agent": agent, "app": app}


async def test_the_user_acts_and_claude_catches_up(world):
    hpc, stdio, browser = world["hpc"], world["stdio"], world["browser"]
    rid = hpc.create_run(jobs=2)
    hpc.start_job(rid, 1)
    await world["studio"].sync()
    save_loc = (await world["studio"].get_run(rid, max_age_s=None)).save_loc

    # Nothing yet, and no browser has said what it shows.
    ctx = await stdio.studio_context()
    assert ctx.studio and not ctx.gui_open and ctx.focus is None and ctx.unseen == 0

    # The GUI reports its focus and a view; the studio logs the cancel itself.
    focus = {"route": "#/x/a/training", "view": "exp", "save_loc": save_loc, "run_id": rid, "tab": "setup",
             "config_path": "/c.yml", "draft_ops": [{"op": "set", "path": "trainer.num_epoch", "value": 6}]}
    assert (await browser.put("/api/studio/focus", json=focus)).status_code == 200
    r = await browser.post("/api/activity", json={"kind": "view", "text": "Opened exp · Monitor", "run_id": rid,
                                                  "save_loc": save_loc})  # fmt: skip
    assert r.status_code == 200 and r.json()["unseen"] == 1
    assert (await browser.post(f"/api/runs/{rid}/cancel", json={})).status_code == 200

    ctx = await stdio.studio_context()
    assert ctx.gui_open and ctx.focus.run_id == rid and ctx.focus.draft_ops[0].path == "trainer.num_epoch"
    assert [e.kind for e in ctx.activity] == ["view", "run.cancelled"] and ctx.unseen == 2
    assert all(e.actor == "user" for e in ctx.activity) and ctx.activity[1].text == f"Cancelled run {rid}"
    assert ctx.seen_up_to == ctx.activity[-1].id
    again = await stdio.studio_context()  # flushed: the cursor moved
    assert again.activity == [] and again.unseen == 0 and again.gui_open

    # A peek doesn't flush, and the browser reading the context never does.
    await browser.post("/api/activity", json={"kind": "log.search", "text": "Searched the log for NaN"})
    assert (await stdio.studio_context(mark_seen=False)).unseen == 1
    assert (await browser.get("/api/studio/context")).json()["unseen"] == 1
    assert (await stdio.studio_context()).unseen == 1
    assert (await stdio.studio_context()).unseen == 0


async def test_the_actor_comes_from_the_authentication(world):
    browser, agent, stdio = world["browser"], world["agent"], world["stdio"]
    # The token can't pretend to be the person: no user kinds, no focus.
    assert (await agent.post("/api/activity", json={"kind": "view", "text": "x"})).status_code == 400
    assert (await agent.put("/api/studio/focus", json={"view": "all"})).status_code == 403
    # ...and the browser can't log tool calls.
    assert (await browser.post("/api/activity", json={"kind": "tool", "text": "x"})).status_code == 400
    assert (await browser.post("/api/activity", json={"kind": "view", "text": "x" * 301})).status_code == 400
    assert (await browser.post("/api/activity", json={"kind": "view", "text": "x",
                                                      "data": {"x": "y" * 9000}})).status_code == 400  # fmt: skip

    info = await stdio.record_activity("agent", "tool", "Looked at run r1", run_id="r1", data={"tool": "get_run"})
    assert info["id"] and info["unseen"] == 0
    page = (await browser.get("/api/activity")).json()
    assert page["entries"][0]["actor"] == "agent" and page["entries"][0]["text"] == "Looked at run r1"
    # Even asking as "user" through the token lands as an agent entry: the body can't choose.
    await stdio.record_activity("user", "tool", "sneaky")
    assert (await browser.get("/api/activity")).json()["entries"][0]["actor"] == "agent"


async def test_repeats_coalesce_but_not_past_what_claude_read(world):
    browser, stdio = world["browser"], world["stdio"]
    draft = {"kind": "draft", "text": "Editing /c.yml: 1 unsaved change", "key": "draft:/c.yml", "path": "/c.yml"}
    await browser.post("/api/activity", json=draft)
    await browser.post("/api/activity", json={**draft, "text": "Editing /c.yml: 2 unsaved changes"})
    ctx = await stdio.studio_context()
    assert len(ctx.activity) == 1 and ctx.activity[0].count == 2 and "2 unsaved" in ctx.activity[0].text
    # Claude has read that entry; a later change is a new one, or Claude would never hear of it.
    await browser.post("/api/activity", json={**draft, "text": "Editing /c.yml: 3 unsaved changes"})
    ctx = await stdio.studio_context()
    assert len(ctx.activity) == 1 and "3 unsaved" in ctx.activity[0].text and ctx.activity[0].count == 1


async def test_show_in_studio_sends_an_event_the_gui_can_open(world):
    hpc, stdio, studio = world["hpc"], world["stdio"], world["studio"]
    rid = hpc.create_run()
    await studio.sync()
    res = await stdio.show_in_studio(run_id=rid, tab="training", note="  the loss\njumps at epoch 34 ")
    assert res["shown"] and res["gui_open"] is False  # no browser has reported a focus
    ev = (await studio.get_events(types=["studio.show"])).events[-1]
    assert ev.data["run_id"] == rid and ev.data["tab"] == "training" and ev.data["note"] == "the loss jumps at epoch 34"
    assert ev.data["save_loc"]
    # Older clients still name the tabs from before the lifecycle tabs; the event carries the new name.
    for old, new in (("monitor", "training"), ("config", "setup"), ("launch", "training"), ("results", "inference")):
        await stdio.show_in_studio(run_id=rid, tab=old)
        assert (await studio.get_events(types=["studio.show"])).events[-1].data["tab"] == new
    with pytest.raises(ServiceError) as e:
        await stdio.show_in_studio(run_id=rid, tab="dashboard")
    assert e.value.code == "bad_request"
    with pytest.raises(ServiceError) as e:
        await stdio.show_in_studio(run_id="train-nope")
    assert e.value.code == "unknown_run"


async def test_without_a_studio_there_is_nothing_to_bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDIT_MCP_HOME", str(tmp_path / "home"))
    hpc = FakeHPC(tmp_path / "hpc")
    lone = Service(home=tmp_path / "home", transports={"fake": FakeTransport("fake", hpc)}, clock=hpc.clock,
                   auto_sync=False, owner=True)  # fmt: skip
    async with lone:
        ctx = await lone.studio_context()
        assert not ctx.studio and not ctx.gui_open
        assert (await lone.record_activity("agent", "tool", "x"))["id"] is None
        with pytest.raises(ServiceError) as e:
            await lone.show_in_studio(run_id="r")
        assert e.value.code == "needs_studio"


async def test_the_guide_pops_as_the_user_clicks_and_logs_each_click(world):
    hpc, stdio, studio, browser = world["hpc"], world["stdio"], world["studio"], world["browser"]
    rid = hpc.create_run()
    await studio.sync()
    g = await stdio.set_guide([GuideStepIn(target="experiment", run_id=rid),
                               GuideStepIn(target="tab:setup", run_id=rid, note="  the   epochs are here "),
                               GuideStepIn(target="button:save", run_id=rid)])  # fmt: skip
    assert [s.target for s in g.steps] == ["experiment", "tab:setup", "button:save"]
    assert g.steps[0].save_loc and g.steps[1].note == "the epochs are here"
    ev = (await studio.get_events(types=["studio.guide"])).events[-1]
    assert [s["target"] for s in ev.data["steps"]] == ["experiment", "tab:setup", "button:save"]

    # The browser restores it on load; only the browser pops, and only the top.
    assert [s["id"] for s in (await browser.get("/api/studio/guide")).json()["steps"]] == [s.id for s in g.steps]
    agent = world["agent"]
    assert (await agent.post("/api/studio/guide/pop", json={"id": g.steps[0].id})).status_code == 403
    r = await browser.post("/api/studio/guide/pop", json={"id": g.steps[1].id})
    assert r.status_code == 200 and r.json()["done"] == 0  # not the top: nothing happens
    r = await browser.post("/api/studio/guide/pop", json={"id": g.steps[0].id})
    assert r.json()["done"] == 1 and [s["target"] for s in r.json()["steps"]] == ["tab:setup", "button:save"]
    r = await browser.post("/api/studio/guide/pop", json={"id": g.steps[1].id, "how": "skipped"})
    assert r.json()["skipped"] == 1

    ctx = await stdio.studio_context()
    assert [e.kind for e in ctx.activity] == ["guide.clicked", "guide.skipped"]
    assert ctx.activity[0].text == "Clicked experiment: step 1 of 3 of Claude's guide."
    assert ctx.activity[1].text == "Skipped tab:setup (the epochs are here): step 2 of 3 of Claude's guide."
    assert ctx.guide.done == 2 and [s.target for s in ctx.guide.steps] == ["button:save"]

    # Stopping it from the browser is the user's; Claude hears of it.
    assert (await browser.delete("/api/studio/guide")).json()["stopped"] is True
    ctx = await stdio.studio_context()
    assert ctx.activity[-1].text == "Stopped Claude's guide with 1 step left" and ctx.guide.stopped


async def test_guide_targets_are_checked(world):
    stdio = world["stdio"]
    for bad in ("tab:dashboard", "button:launch-missiles", "panel:<script>", "field:", "experiment"):
        with pytest.raises(ServiceError) as e:
            await stdio.set_guide([GuideStepIn(target=bad)])
        assert e.value.code == "bad_request", bad
    with pytest.raises(ServiceError) as e:
        await stdio.set_guide([GuideStepIn(target="nav:all")] * 13)
    assert e.value.code == "bad_request"
    with pytest.raises(ServiceError) as e:
        await stdio.set_guide([GuideStepIn(target="tab:setup", run_id="train-nope")])
    assert e.value.code == "unknown_run"
    ok = await stdio.set_guide([GuideStepIn(target="field:data.source.ERA5.levels"),
                                GuideStepIn(target="button:connect:derecho"), GuideStepIn(target="nav:activity"),
                                GuideStepIn(target="button:launch")])  # fmt: skip
    assert len(ok.steps) == 4
    # The tabs from before the lifecycle tabs map to the new ones.
    old = await stdio.set_guide([GuideStepIn(target=f"tab:{t}") for t in ("monitor", "config", "launch", "results")]
                                + [GuideStepIn(target="tab:testing")])  # fmt: skip
    assert [x.target for x in old.steps] == ["tab:training", "tab:setup", "tab:training", "tab:inference", "tab:testing"]
    assert (await stdio.set_guide([])).steps == []
