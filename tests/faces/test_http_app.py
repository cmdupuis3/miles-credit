"""The credit-studio HTTP face: auth, JSON API, SSE, and MCP over streamable HTTP."""

import json
import socket
import threading
import time

import anyio
import pytest
from starlette.testclient import TestClient

from credit_mcp.faces.http_app import COOKIE, EventStream, create_app

from .fakes import ROLLOUT_ID, TRAIN_ID, FakeService

TOKEN = "test-token-0123456789"
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def app(fake: FakeService):
    return create_app(fake, TOKEN, port=PORT, keepalive_s=0.05)


@pytest.fixture
def client(app):
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        yield c


# ---- auth and host checks ----------------------------------------------------------


def test_healthz_is_open(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"ok": True}


@pytest.mark.parametrize("path", ["/", "/api/runs", "/events", "/mcp", f"/api/runs/{TRAIN_ID}"])
def test_auth_required(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 401
    assert TOKEN not in r.text


def test_wrong_token_and_query_token_rejected(client: TestClient) -> None:
    assert client.get("/api/runs", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get(f"/api/runs?token={TOKEN}").status_code == 401
    assert client.get(f"/events?token={TOKEN}").status_code == 401


def test_bearer_ok(client: TestClient, fake: FakeService) -> None:
    assert fake.started
    r = client.get("/api/runs", headers=AUTH)
    assert r.status_code == 200
    assert {x["run_id"] for x in r.json()} == {TRAIN_ID, ROLLOUT_ID}
    train = next(x for x in r.json() if x["run_id"] == TRAIN_ID)
    assert train["epoch_tail"]["values"] == [0.5, 0.49, 0.48]  # the GUI's sparklines (Amendment 9); MCP drops it


def test_login_sets_cookie_and_redirects(app, client: TestClient) -> None:
    assert client.get("/login?t=wrong").status_code == 401
    assert client.get(f"/login?t={TOKEN}").status_code == 401  # the long-lived token never works in a URL
    code = app.state.login_codes.issue()
    r = client.get(f"/login?t={code}")
    # A page that moves on to / itself, so the move is a same-site navigation and the Strict cookie goes with it.
    assert r.status_code == 200 and 'http-equiv="refresh" content="0;url=/"' in r.text
    assert "<script" not in r.text and "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store" and code not in r.text
    assert client.get(f"/login?t={code}").status_code == 401  # one use only
    set_cookie = r.headers["set-cookie"]
    assert f"{COOKIE}=" in set_cookie and "HttpOnly" in set_cookie and "SameSite=strict" in set_cookie.replace(
        "Strict", "strict") and "Path=/" in set_cookie
    assert client.get("/api/runs").status_code == 200  # the session cookie from /login
    assert TOKEN not in r.headers["set-cookie"]
    page = client.get("/")
    assert page.status_code == 200 and "/api/runs" in page.text and TOKEN not in page.text


def test_login_link_needs_auth_and_mints_one_time_codes(app, client: TestClient) -> None:
    assert client.post("/api/login-link").status_code == 401
    # The token must never mint a browser session (S4 review 1.1): a session can approve.
    r = client.post("/api/login-link", headers=AUTH)
    assert r.status_code == 403 and r.json()["error"]["code"] == "approval_required"
    browser_session(client)
    url = client.post("/api/login-link").json()["url"]
    assert url.startswith(f"{BASE}/login?t=") and TOKEN not in url
    code = url.split("t=", 1)[1]
    assert client.get(f"/login?t={code}").status_code == 200


def test_login_codes_expire() -> None:
    from credit_mcp.faces.http_app import LoginCodes

    codes = LoginCodes(ttl_s=-1)
    assert not codes.redeem(codes.issue())


def test_bad_host_rejected(fake: FakeService) -> None:
    # One app per TestClient: the MCP session manager can only run once per app.
    with TestClient(create_app(fake, TOKEN, port=PORT), base_url="http://evil.example:8765") as c:
        assert c.get("/healthz").status_code == 421
        assert c.get("/api/runs", headers=AUTH).status_code == 421
    with TestClient(create_app(fake, TOKEN, port=PORT), base_url="http://127.0.0.1:9999") as c:
        assert c.get("/api/runs", headers=AUTH).status_code == 421
    with TestClient(create_app(fake, TOKEN, port=PORT), base_url=f"http://localhost:{PORT}") as c:
        assert c.get("/api/runs", headers=AUTH).status_code == 200


def test_foreign_origin_refused_on_post(client: TestClient) -> None:
    body = {"kind": "train", "config": "/glade/work/u/exp/config.yml"}
    r = client.post("/api/plans", json=body, headers={**AUTH, "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/plans", json=body, headers={**AUTH, "Origin": BASE})
    assert r.status_code == 200


# ---- JSON API ---------------------------------------------------------------------


def test_api_runs_and_details(client: TestClient) -> None:
    r = client.get(f"/api/runs/{TRAIN_ID}", headers=AUTH)
    assert r.json()["state"] == "running"
    assert client.get("/api/runs?states=completed", headers=AUTH).json()[0]["run_id"] == ROLLOUT_ID
    m = client.get(f"/api/runs/{TRAIN_ID}/metrics?columns=epoch,train_loss", headers=AUTH).json()
    assert m["columns"] == ["epoch", "train_loss"]
    ev = client.get(f"/api/runs/{TRAIN_ID}/events?after=1&types=train.epoch", headers=AUTH).json()
    assert [e["type"] for e in ev["events"]] == ["train.epoch"]
    assert client.get(f"/api/runs/{TRAIN_ID}/logs?grep=WARNING", headers=AUTH).json()["text"] == "WARNING lr low"
    assert client.get(f"/api/runs/{TRAIN_ID}/outputs", headers=AUTH).json()["checkpoints"]
    assert client.get(f"/api/runs/{TRAIN_ID}/diagnosis", headers=AUTH).json()["signal"] == "TERM"
    assert client.get("/api/hosts", headers=AUTH).json()[0]["name"] == "casper"
    assert client.get("/api/examples", headers=AUTH).json() == ["example-v2026.2.yml"]


def test_api_errors(client: TestClient, fake: FakeService) -> None:
    r = client.get("/api/runs/nope", headers=AUTH)
    assert r.status_code == 404 and r.json()["error"]["code"] == "unknown_run"
    r = client.post("/api/plans", json={"kind": "bogus", "config": "/x"}, headers=AUTH)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    fake.connection = "needs_login"
    r = client.post("/api/plans", json={"kind": "train", "config": "/x"}, headers=AUTH)
    assert r.status_code == 503
    assert r.json()["error"]["data"]["login_command"].startswith("ssh ")


def test_api_plan_start(client: TestClient, fake: FakeService) -> None:
    plan = client.post("/api/plans", json={"kind": "train", "config": "/glade/work/u/exp/config.yml",
                                           "options": {"gpus": 4}}, headers=AUTH).json()
    assert plan["plan_id"].startswith("plan-")
    r = client.post(f"/api/plans/{plan['plan_id']}/start", headers=AUTH)
    assert r.status_code == 403 and r.json()["error"]["code"] == "approval_required"  # the token can't spend (S4)
    browser_session(client)
    snap = client.post(f"/api/plans/{plan['plan_id']}/start").json()
    assert snap["state"] == "queued" and snap["created_by"] == "gui"
    assert fake.calls[-1] == ("start_run", {"plan_id": plan["plan_id"], "created_by": "gui"})
    again = client.post(f"/api/plans/{plan['plan_id']}/start")
    assert again.status_code == 410


def test_api_configs(client: TestClient) -> None:
    cfg = client.get("/api/configs?path=/glade/work/u/exp/config.yml", headers=AUTH).json()
    edit = {"path": cfg["path"], "ops": [{"op": "set", "path": "trainer.num_epoch", "value": 5}]}
    assert client.post("/api/configs/edit", headers=AUTH, json={**edit, "write": False}).status_code == 200  # preview
    assert client.post("/api/configs/edit", headers=AUTH, json=edit).status_code == 403  # a write needs a session
    browser_session(client)
    r = client.post("/api/configs/edit", json={
        "path": cfg["path"], "ops": [{"op": "set", "path": "trainer.num_epoch", "value": 5}],
        "if_sha256": cfg["sha256"]})
    assert r.status_code == 200 and r.json()["written"] is True
    r = client.post("/api/configs/edit", json={
        "path": cfg["path"], "ops": [{"op": "set", "path": "x", "value": 1}], "if_sha256": cfg["sha256"]})
    assert r.status_code == 409
    r = client.post("/api/configs/copy-template",
                    json={"name": "example-v2026.2.yml", "dest": "/glade/work/u/c2.yml"})
    assert r.status_code == 200
    assert client.post("/api/configs/convert", json={"path": "/x.yml"}).status_code == 501


def test_api_nan_is_valid_json(client: TestClient, fake: FakeService) -> None:
    fake.runs[TRAIN_ID].progress.loss = float("inf")
    r = client.get(f"/api/runs/{TRAIN_ID}", headers=AUTH)
    assert "Infinity" in r.text and json.loads(r.text)["progress"]["loss"] == "Infinity"


# ---- SSE ----------------------------------------------------------------------------


def _parse_sse(text: str) -> list[dict]:
    out = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "data" in fields:
            out.append({"id": fields.get("id"), "data": json.loads(fields["data"])})
    return out


def test_sse_replay_and_filters(client: TestClient, fake: FakeService) -> None:
    fake.live = False  # finite stream: replay only
    r = client.get("/events", headers={**AUTH, "Last-Event-ID": "2"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(r.text)
    assert [e["data"]["seq"] for e in events] == [3, 4, 5]
    assert all(e["id"] == str(e["data"]["seq"]) for e in events)
    r = client.get(f"/events?runs={ROLLOUT_ID}&after=0", headers=AUTH)
    assert [e["data"]["run_id"] for e in _parse_sse(r.text)] == [ROLLOUT_ID]
    r = client.get("/events?types=checkpoint.saved,run.created&after=0", headers=AUTH)
    assert [e["data"]["type"] for e in _parse_sse(r.text)] == ["run.created", "checkpoint.saved", "run.created"]
    # Last-Event-ID wins over ?after
    r = client.get("/events?after=0", headers={**AUTH, "Last-Event-ID": "4"})
    assert [e["data"]["seq"] for e in _parse_sse(r.text)] == [5]
    assert client.get("/events", headers={**AUTH, "Last-Event-ID": "x"}).status_code == 400


def test_sse_cookie_auth(client: TestClient, fake: FakeService) -> None:
    fake.live = False
    client.cookies.set(COOKIE, TOKEN)  # the token is never a browser session (S4)
    assert client.get("/events?after=4").status_code == 401
    client.cookies.clear()
    browser_session(client)
    assert client.get("/events?after=4").status_code == 200


def browser_session(client: TestClient) -> None:
    assert client.get(f"/login?t={client.app.state.login_codes.issue()}").status_code == 200


@pytest.mark.anyio
async def test_sse_live_keepalive_and_disconnect(fake: FakeService) -> None:
    chunks: list[str] = []
    disconnect = anyio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.body" and msg.get("body"):
            chunks.append(msg["body"].decode())

    scope = {"type": "http", "method": "GET", "path": "/events", "headers": [], "query_string": f"runs={TRAIN_ID}".encode()}
    stream = EventStream(fake, keepalive_s=0.05)
    async with anyio.create_task_group() as tg:
        tg.start_soon(stream, scope, receive, send)
        await anyio.sleep(0.12)
        await fake.emit("train.epoch", TRAIN_ID, {"epoch": 35})
        await fake.emit("train.epoch", ROLLOUT_ID, {"epoch": 1})  # filtered out
        await anyio.sleep(0.05)
        disconnect.set()
    body = "".join(chunks)
    assert ": keepalive" in body
    events = _parse_sse(body)
    assert [(e["id"], e["data"]["data"]["epoch"]) for e in events] == [("6", 35)]
    assert not fake._subscribers  # subscription closed on disconnect


# ---- MCP over streamable HTTP (real uvicorn on a loopback port) -------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.anyio
async def test_mcp_over_http(fake: FakeService) -> None:
    import httpx2
    import uvicorn
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    port = _free_port()
    app = create_app(fake, TOKEN, port=port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx2.AsyncClient(headers=AUTH) as http:
            async with Client(streamable_http_client(url, http_client=http)) as c:
                r = await c.call_tool("get_run", {"run_id": TRAIN_ID})
                assert not r.is_error and r.structured_content["state"] == "running"
        async with httpx2.AsyncClient() as http:
            resp = await http.post(url, json={})
            assert resp.status_code == 401
    finally:
        server.should_exit = True
        thread.join(timeout=5)


# ---- fix round 1 ------------------------------------------------------------------


def test_foreign_origin_refused_on_get(client: TestClient) -> None:
    assert client.get("/api/runs", headers={**AUTH, "Origin": "https://evil.example"}).status_code == 403
    assert client.get("/events", headers={**AUTH, "Origin": "http://localhost:9999"}).status_code == 403
    assert client.get("/healthz", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/runs", headers={**AUTH, "Origin": BASE}).status_code == 200


@pytest.mark.anyio
async def test_sse_stalled_client_is_dropped(fake: FakeService) -> None:
    started = anyio.Event()

    async def receive():
        await anyio.sleep_forever()

    async def send(msg):
        if msg["type"] == "http.response.start":
            started.set()
            return
        await anyio.sleep_forever()  # the client never reads

    scope = {"type": "http", "method": "GET", "path": "/events", "headers": [], "query_string": b""}
    with anyio.fail_after(3):
        await EventStream(fake, keepalive_s=0.05, send_timeout_s=0.2)(scope, receive, send)
    assert started.is_set()
    assert not fake._subscribers  # the service subscription was closed


@pytest.mark.anyio
async def test_sse_drops_duplicates_at_handoff() -> None:
    from credit_mcp.models import LocalEvent

    from .fakes import NOW

    closed = []

    class Dup:
        async def subscribe(self, run_ids=None, types=None, after=None):
            try:
                for seq in (3, 4, 4, 5, 3, 6):  # replay overlaps the first live events
                    yield LocalEvent(seq=seq, ts=NOW, type="x")
            finally:
                closed.append(True)

    chunks: list[str] = []

    async def receive():
        await anyio.sleep_forever()

    async def send(msg):
        if msg["type"] == "http.response.body" and msg.get("body"):
            chunks.append(msg["body"].decode())

    scope = {"type": "http", "method": "GET", "path": "/events", "headers": [(b"last-event-id", b"2")],
             "query_string": b""}
    with anyio.fail_after(3):
        await EventStream(Dup(), keepalive_s=10)(scope, receive, send)
    assert [e["id"] for e in _parse_sse("".join(chunks))] == ["3", "4", "5", "6"]
    assert closed == [True]


# ---- S4: the token asks, the browser session approves ------------------------------------------


def test_remote_refuses_mutating_verbs(client: TestClient) -> None:
    for verb, req in (("submit", {}), ("cancel", {}), ("write", {}), ("adopt", {}), ("build_config", {"write": True})):
        r = client.post("/api/remote/casper", headers=AUTH, json={"verb": verb, "request": req})
        assert r.status_code == 403 and r.json()["error"]["code"] == "approval_required", verb


def test_approvals_need_the_browser_session(client: TestClient, fake: FakeService) -> None:
    fake.approvals["appr-1"] = {"approval_id": "appr-1", "action": "cancel_run", "host": "casper",
                                "args": {"run_id": TRAIN_ID}, "summary": {"title": "Cancel run x"},
                                "state": "pending", "result": None, "error": None, "requested_by": "mcp"}
    assert [x["approval_id"] for x in client.get("/api/approvals?states=pending", headers=AUTH).json()] == ["appr-1"]
    r = client.post("/api/approvals/appr-1/approve", headers=AUTH, json={})
    assert r.status_code == 403 and fake.approvals["appr-1"]["state"] == "pending"  # the token can't approve
    assert client.post("/api/approvals/appr-1/sideways", headers=AUTH).status_code in (400, 403)
    browser_session(client)
    r = client.post("/api/approvals/appr-1/approve", json={})
    assert r.status_code == 200 and r.json()["state"] == "done"
    assert any(m == "cancel_run" for m, _ in fake.calls)
    page = client.get("/").text
    assert "/api/approvals" in page and "Approve" in page and "confirm_gpu_hours" in page


# ---- the GUI (credit-gui DESIGN §6, §9 gap 9) ------------------------------------------


@pytest.fixture
def gui(tmp_path):
    d = tmp_path / "gui"
    (d / "assets").mkdir(parents=True)
    (d / "index.html").write_text('<!doctype html><title>CREDIT Studio</title><script type="module" '
                                  'src="/assets/index-abc.js"></script>')
    (d / "assets" / "index-abc.js").write_text("console.log('gui')")
    (d / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    return d


def test_gui_served_with_csp(fake: FakeService, gui) -> None:
    with TestClient(create_app(fake, TOKEN, port=PORT, gui_dir=gui), base_url=BASE) as c:
        page = c.get("/", headers=AUTH)
        assert page.status_code == 200 and "/assets/index-abc.js" in page.text
        csp = page.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "script-src 'self'" in csp and "unsafe-inline" not in csp
        assert "frame-ancestors 'none'" in csp and page.headers["x-content-type-options"] == "nosniff"
        js = c.get("/assets/index-abc.js", headers=AUTH)
        assert js.status_code == 200 and "javascript" in js.headers["content-type"]
        assert c.get("/favicon.svg", headers=AUTH).status_code == 200
        assert c.get("/assets/missing.js", headers=AUTH).status_code == 404
        assert c.get("/assets/../index.html", headers=AUTH).status_code in (400, 404)


def test_gui_needs_auth_and_says_how_to_log_in(fake: FakeService, gui) -> None:
    with TestClient(create_app(fake, TOKEN, port=PORT, gui_dir=gui), base_url=BASE) as c:
        page = c.get("/")
        assert page.status_code == 401 and "credit-studio printed" in page.text and "/assets/" not in page.text
        assert c.get("/assets/index-abc.js").status_code == 401
        assert c.get("/api/runs").json()["error"]["code"] == "unauthorized"  # the API still answers in JSON


def test_without_a_build_the_placeholder_is_served(fake: FakeService, tmp_path) -> None:
    with TestClient(create_app(fake, TOKEN, port=PORT, gui_dir=tmp_path / "none"), base_url=BASE) as c:
        page = c.get("/", headers=AUTH)
        assert page.status_code == 200 and "/api/runs" in page.text
        assert c.get("/assets/index.js", headers=AUTH).status_code == 404


def test_start_passes_a_typed_confirmation_from_the_session_only(client: TestClient, fake: FakeService) -> None:
    plan = client.post("/api/plans", json={"kind": "train", "config": "/glade/work/u/exp/config.yml"},
                       headers=AUTH).json()
    r = client.post(f"/api/plans/{plan['plan_id']}/start", headers=AUTH, json={"confirm_gpu_hours": 56})
    assert r.status_code == 403  # the token can't spend, typed confirmation or not
    browser_session(client)
    assert client.post(f"/api/plans/{plan['plan_id']}/start", json={"confirm_gpu_hours": 56}).status_code == 200
    assert fake.calls[-1][1]["confirm_gpu_hours"] == 56.0
    bad = client.post("/api/plans/plan-x/start", json={"confirm_gpu_hours": "lots"})
    assert bad.status_code == 400
