"""The credit-studio HTTP face: auth, JSON API, SSE, and MCP over streamable HTTP, over the real Service and fake HPC.

Most tests drive the app through Starlette's TestClient, whose lifespan starts the service in the client's own loop.
SSE never ends by itself, so those tests call the ASGI app directly and disconnect after a moment."""

import json
import socket
import threading
import time

import anyio
import pytest
import httpx2
from starlette.testclient import TestClient

from credit_mcp.faces.http_app import COOKIE, GUI_CSP, EventStream, create_app

from ..conftest import make_service

TOKEN = "test-token-0123456789"
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def service(tmp_path, hpc, world):
    """Not started: the app's lifespan starts it, in the loop that serves the requests."""
    return make_service(tmp_path, hpc)


@pytest.fixture
def app(service):
    return create_app(service, TOKEN, port=PORT, keepalive_s=0.05)


def submitted(hpc) -> list[dict]:
    return [r for v, r in hpc.calls if v == "submit"]


@pytest.fixture
def client(app):
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        yield c


# ---- auth and host checks ----------------------------------------------------------


def test_healthz_is_open(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"ok": True}


@pytest.mark.parametrize("path", ["/api/runs", "/api/experiments", "/events", "/mcp", "/api/runs/train-20261030T120000-a1b2"])
def test_auth_required(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 401
    assert TOKEN not in r.text


def test_wrong_token_and_query_token_rejected(client: TestClient) -> None:
    assert client.get("/api/runs", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get(f"/api/runs?token={TOKEN}").status_code == 401
    assert client.get(f"/events?token={TOKEN}").status_code == 401


def test_bearer_ok(client: TestClient, service, world) -> None:
    assert service.is_owner  # started by the app's lifespan
    r = client.get("/api/runs", headers=AUTH)
    assert r.status_code == 200
    assert {x["run_id"] for x in r.json()} == {world.train, world.rollout}
    train = next(x for x in r.json() if x["run_id"] == world.train)
    # the GUI's sparklines (CONTRACTS "Run state and health"); MCP drops it
    assert train["epoch_tail"]["values"] == [0.5, 0.48]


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
    assert page.status_code == 200 and "npm run build" in page.text and TOKEN not in page.text


def test_login_link_needs_auth_and_mints_one_time_codes(app, client: TestClient) -> None:
    assert client.post("/api/login-link").status_code == 401
    # The token must never mint a browser session (S4 review 1.1): a session can approve.
    r = client.post("/api/login-link", headers=AUTH)
    assert r.status_code == 403 and r.json()["error"]["code"] == "approval_required"
    browser_session(client)
    url = client.post("/api/login-link").json()["url"]
    # localhost, not 127.0.0.1: the pane opens only localhost URLs, and the cookie belongs to one name
    assert url.startswith(f"http://localhost:{PORT}/login?t=") and TOKEN not in url
    code = url.split("t=", 1)[1]
    assert client.get(f"/login?t={code}").status_code == 200


def test_login_codes_expire() -> None:
    from credit_mcp.faces.http_app import LoginCodes

    codes = LoginCodes(ttl_s=-1)
    assert not codes.redeem(codes.issue())


def test_bad_host_rejected(tmp_path, hpc) -> None:
    # One app per TestClient: the MCP session manager can only run once per app.
    with TestClient(create_app(make_service(tmp_path, hpc), TOKEN, port=PORT), base_url="http://evil.example:8765") as c:
        assert c.get("/healthz").status_code == 421
        assert c.get("/api/runs", headers=AUTH).status_code == 421
    with TestClient(create_app(make_service(tmp_path, hpc), TOKEN, port=PORT), base_url="http://127.0.0.1:9999") as c:
        assert c.get("/api/runs", headers=AUTH).status_code == 421
    with TestClient(create_app(make_service(tmp_path, hpc), TOKEN, port=PORT), base_url=f"http://localhost:{PORT}") as c:
        assert c.get("/api/runs", headers=AUTH).status_code == 200


def test_foreign_origin_refused_on_post(client: TestClient, world) -> None:
    body = {"kind": "train", "config": world.cfg, "cluster": "derecho"}
    r = client.post("/api/plans", json=body, headers={**AUTH, "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/plans", json=body, headers={**AUTH, "Origin": BASE})
    assert r.status_code == 200


# ---- JSON API ---------------------------------------------------------------------


def test_api_runs_and_details(client: TestClient, world, hpc) -> None:
    train = world.train
    r = client.get(f"/api/runs/{train}", headers=AUTH)
    assert r.json()["state"] == "running"
    assert [x["run_id"] for x in client.get("/api/runs?states=completed", headers=AUTH).json()] == [world.rollout]
    m = client.get(f"/api/runs/{train}/metrics?columns=epoch,train_loss", headers=AUTH).json()
    assert m["columns"] == ["epoch", "train_loss"] and m["rows"] == [[0, 0.52], [1, 0.46]]
    ev = client.get(f"/api/runs/{train}/events?after=1&types=train.epoch", headers=AUTH).json()
    assert [e["type"] for e in ev["events"]] == ["train.epoch", "train.epoch"]
    assert client.get(f"/api/runs/{train}/logs?grep=WARNING", headers=AUTH).json()["text"].strip() == "WARNING lr low"
    assert client.get(f"/api/runs/{train}/outputs", headers=AUTH).json()["checkpoints"]
    # A run killed at walltime: the diagnosis says so.
    killed = hpc.create_run(jobs=2)
    hpc.start_job(killed, 1)
    hpc.signal_job(killed, 1, walltime=True)
    d = client.get(f"/api/runs/{killed}/diagnosis", headers=AUTH).json()
    assert d["run_id"] == killed and "walltime" in d["summary"]
    assert client.get("/api/hosts", headers=AUTH).json()[0]["name"] == "fake"
    assert client.get("/api/examples", headers=AUTH).json() == ["smoke"]


def test_api_experiments(client: TestClient, world) -> None:
    xs = client.get("/api/experiments?max_age_s=0", headers=AUTH).json()
    train = next(x for x in xs if world.train in x["run_ids"])
    assert train["key"] == f"{world.exp}/wx" and train["name"] == "wx" and train["focus_run_id"] == world.train
    assert train["attention"] == [] and [s["key"] for s in train["stages"]][3] == "train"
    assert train["stages"][3]["status"] == "active" and train["editable_config"] == train["config"]
    # A pending approval to cancel the train run: its experiment needs the person, and comes first.
    asked = client.post("/api/approvals", headers=AUTH, json={"action": "cancel_run", "args": {"run_id": world.train}})
    xs = client.get("/api/experiments", headers=AUTH).json()
    assert xs[0]["run_ids"] == [world.train] and xs[0]["attention"] == ["approval waiting"]
    assert xs[0]["approval_ids"] == [asked.json()["approval_id"]]
    assert {x["focus_run_id"] for x in xs} == {world.train, world.rollout}


def test_api_errors(client: TestClient, world, hpc) -> None:
    r = client.get("/api/runs/nope", headers=AUTH)
    assert r.status_code == 404 and r.json()["error"]["code"] == "unknown_run"
    r = client.post("/api/plans", json={"kind": "bogus", "config": "/x"}, headers=AUTH)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    hpc.needs_login = True
    r = client.post("/api/plans", json={"kind": "train", "config": world.cfg}, headers=AUTH)
    assert r.status_code == 503
    assert r.json()["error"]["data"]["login_command"].startswith("ssh ")


def test_api_plan_error_names_the_field(client: TestClient, world, hpc) -> None:
    hpc.fail["plan"] = ("config_error", "options.walltime must be a pbs walltime ([[HH:]MM:]SS), not '12h'",
                        {"field": "walltime"})  # as credit.remote sends it
    r = client.post("/api/plans", json={"kind": "train", "config": world.cfg, "options": {"walltime": "12h"}},
                    headers=AUTH)
    assert r.status_code == 422 and r.json()["error"]["data"]["field"] == "walltime"


def test_api_plan_start(client: TestClient, world, hpc) -> None:
    plan = client.post("/api/plans", json={"kind": "train", "config": world.cfg, "cluster": "derecho",
                                           "options": {"gpus": 4}}, headers=AUTH).json()
    assert plan["plan_id"].startswith("plan-")
    r = client.post(f"/api/plans/{plan['plan_id']}/start", headers=AUTH)
    assert r.status_code == 403 and r.json()["error"]["code"] == "approval_required"  # the token can't spend (S4)
    browser_session(client)
    snap = client.post(f"/api/plans/{plan['plan_id']}/start").json()
    assert snap["state"] == "queued" and snap["created_by"] == "gui"
    assert [s["created_by"] for s in submitted(hpc)] == ["gui"] and "confirm_gpu_hours" not in submitted(hpc)[0]
    again = client.post(f"/api/plans/{plan['plan_id']}/start")
    assert again.status_code == 410


def test_api_configs(client: TestClient, world) -> None:
    cfg = client.get(f"/api/configs?path={world.cfg}", headers=AUTH).json()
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
    r = client.post("/api/configs/copy-template", json={"name": "smoke", "dest": f"{world.exp}/c2.yml"})
    assert r.status_code == 200
    assert client.post("/api/configs/convert", json={"path": world.cfg}).status_code == 501


def test_api_nan_is_valid_json(client: TestClient, world, hpc) -> None:
    hpc.train_epoch(world.train, 1, epoch=2, batches=1, train_loss=float("inf"))
    r = client.get(f"/api/runs/{world.train}?max_age_s=0", headers=AUTH)
    assert "Infinity" in r.text and json.loads(r.text)["progress"]["loss"] == "Infinity"


# ---- SSE ----------------------------------------------------------------------------


def _parse_sse(text: str) -> list[dict]:
    out = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "data" in fields:
            out.append({"id": fields.get("id"), "data": json.loads(fields["data"])})
    return out


async def asgi_get(app, path: str, headers: dict[str, str], linger_s: float = 0.3) -> tuple[int, dict[str, str], str]:
    """GET `path` through the whole ASGI app (middleware included), then leave after `linger_s`: an SSE response
    never ends by itself, and the test clients wait for the end. Returns (status, headers, body)."""
    start: dict = {}
    chunks: list[str] = []
    left = anyio.Event()

    async def receive():
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.start":
            start.update(msg)
        elif msg["type"] == "http.response.body" and msg.get("body"):
            chunks.append(msg["body"].decode())

    route, _, query = path.partition("?")
    hdrs = [(b"host", f"127.0.0.1:{PORT}".encode())] + [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": route, "raw_path": route.encode(), "query_string": query.encode(), "root_path": "",
             "headers": hdrs, "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", PORT)}
    async with anyio.create_task_group() as tg:
        tg.start_soon(app, scope, receive, send)
        await anyio.sleep(linger_s)
        left.set()
    return start["status"], {k.decode(): v.decode() for k, v in start.get("headers", [])}, "".join(chunks)


@pytest.mark.anyio
async def test_sse_replay_and_filters(app, service, world) -> None:
    async with app.router.lifespan_context(app):
        await service.sync()
        evs = (await service.get_events()).events
        seqs = [e.seq for e in evs]
        status, headers, body = await asgi_get(app, "/events", {**AUTH, "Last-Event-ID": str(seqs[1])})
        assert status == 200 and headers["content-type"].startswith("text/event-stream")
        events = _parse_sse(body)
        assert [e["data"]["seq"] for e in events] == seqs[2:]
        assert all(e["id"] == str(e["data"]["seq"]) for e in events)
        _, _, body = await asgi_get(app, f"/events?runs={world.rollout}&after=0", AUTH)
        assert [e["data"]["seq"] for e in _parse_sse(body)] == [e.seq for e in evs if e.run_id == world.rollout]
        _, _, body = await asgi_get(app, "/events?types=checkpoint.saved,run.created&after=0", AUTH)
        want = [e.type for e in evs if e.type in ("checkpoint.saved", "run.created")]
        assert [e["data"]["type"] for e in _parse_sse(body)] == want and "checkpoint.saved" in want
        # Last-Event-ID wins over ?after
        _, _, body = await asgi_get(app, "/events?after=0", {**AUTH, "Last-Event-ID": str(seqs[-2])})
        assert [e["data"]["seq"] for e in _parse_sse(body)] == [seqs[-1]]
        status, _, _ = await asgi_get(app, "/events", {**AUTH, "Last-Event-ID": "x"})
        assert status == 400


@pytest.mark.anyio
async def test_sse_cookie_auth(app) -> None:
    async with app.router.lifespan_context(app):
        # the token is never a browser session (S4)
        assert (await asgi_get(app, "/events", {"Cookie": f"{COOKIE}={TOKEN}"}, linger_s=0.05))[0] == 401
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as browser:
            assert (await browser.get(f"/login?t={app.state.login_codes.issue()}")).status_code == 200
            sid = browser.cookies[COOKIE]
        assert (await asgi_get(app, "/events", {"Cookie": f"{COOKIE}={sid}"}, linger_s=0.05))[0] == 200


def browser_session(client: TestClient) -> None:
    assert client.get(f"/login?t={client.app.state.login_codes.issue()}").status_code == 200


@pytest.mark.anyio
async def test_sse_live_keepalive_and_disconnect(svc, world, hpc) -> None:
    await svc.sync()
    chunks: list[str] = []
    disconnect = anyio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.body" and msg.get("body"):
            chunks.append(msg["body"].decode())

    scope = {"type": "http", "method": "GET", "path": "/events", "headers": [],
             "query_string": f"runs={world.train}".encode()}
    stream = EventStream(svc, keepalive_s=0.05)
    async with anyio.create_task_group() as tg:
        tg.start_soon(stream, scope, receive, send)
        await anyio.sleep(0.12)
        assert svc._consumers.get(world.train) == 1  # the stream follows its run while it lasts
        hpc.train_epoch(world.train, 1, epoch=2, batches=1)
        hpc.create_run()  # another run: filtered out
        await svc.sync()
        await anyio.sleep(0.1)
        disconnect.set()
    body = "".join(chunks)
    assert ": keepalive" in body
    events = _parse_sse(body)
    assert events and {e["data"]["run_id"] for e in events} == {world.train}
    assert [e["data"]["data"]["epoch"] for e in events if e["data"]["type"] == "train.epoch"] == [2]
    assert world.train not in svc._consumers  # subscription closed on disconnect


# ---- MCP over streamable HTTP (real uvicorn on a loopback port) -------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.anyio
async def test_mcp_over_http(service, world) -> None:
    import httpx2
    import uvicorn
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    port = _free_port()
    app = create_app(service, TOKEN, port=port)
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
                r = await c.call_tool("get_run", {"run_id": world.train})
                assert not r.is_error and r.structured_content["state"] == "running"
        async with httpx2.AsyncClient() as http:
            resp = await http.post(url, json={})
            assert resp.status_code == 401
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.mark.anyio
async def test_studio_stops_with_an_open_event_stream(tmp_path, hpc) -> None:
    """Ctrl-C must stop the studio even while a browser tab holds `/events` open (an SSE response never ends by
    itself): uvicorn would otherwise wait for it forever, and never run the lifespan that removes studio.json."""
    from credit_mcp.faces.http_app import studio_server

    port = _free_port()
    home = tmp_path / "studio-home"
    app = create_app(make_service(tmp_path, hpc), TOKEN, port=port, home=home)
    server = studio_server(app, port=port)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert (home / "studio.json").exists()
    async with httpx2.AsyncClient(headers=AUTH, timeout=None) as http:
        async with http.stream("GET", f"http://127.0.0.1:{port}/events") as resp:
            assert resp.status_code == 200
            server.should_exit = True  # what Ctrl-C does
            stopped_at = time.monotonic()
            await anyio.to_thread.run_sync(thread.join, 15)
    assert not thread.is_alive(), "the studio is still waiting for the event stream to close"
    assert time.monotonic() - stopped_at < 10
    assert not (home / "studio.json").exists()
    # The port is free at once, even to a plain bind (no SO_REUSEADDR): no TIME_WAIT is left on it, so a launcher
    # that checks the port this way starts the next studio there instead of moving it.
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


@pytest.mark.anyio
async def test_an_idle_keep_alive_connection_does_not_hold_the_port(tmp_path, hpc) -> None:
    """A client that keeps an idle connection and never closes it (the desktop app's preview does) must not leave
    the port half-closed after the studio exits: the studio leaves idle connections open, and resets them at exit."""
    from credit_mcp.faces.http_app import studio_server

    port = _free_port()
    server = studio_server(create_app(make_service(tmp_path, hpc), TOKEN, port=port, home=tmp_path / "h"), port=port)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    with socket.create_connection(("127.0.0.1", port)) as client:  # one request, then idle; never closed by us
        client.sendall(f"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        assert client.recv(4096).startswith(b"HTTP/1.1 200")
        await anyio.sleep(6)  # past uvicorn's default 5 s keep-alive, which would have closed it from our side
        server.should_exit = True
        await anyio.to_thread.run_sync(thread.join, 15)
        assert not thread.is_alive()
        with socket.socket() as s:  # a plain bind, as the desktop app's launcher checks the port
            s.bind(("127.0.0.1", port))


@pytest.mark.anyio
async def test_a_second_studio_leaves_the_running_ones_file_alone(tmp_path, hpc) -> None:
    """A second credit-studio (say, from a terminal while the first runs elsewhere) used to overwrite studio.json,
    fail to bind the port, and remove the file on its way out: Claude's credit-mcp then lost the running studio."""
    import os

    from credit_mcp.core.delegate import read_studio_info, write_studio_info

    home = tmp_path / "studio-home"
    write_studio_info(home, "http://127.0.0.1:8765", pid=os.getppid())  # a live process that isn't this one
    before = (home / "studio.json").read_text()
    app = create_app(make_service(tmp_path, hpc), TOKEN, port=8765, home=home)
    with pytest.raises(RuntimeError, match="already running"):
        async with app.router.lifespan_context(app):
            pass
    assert (home / "studio.json").read_text() == before and read_studio_info(home)["pid"] == os.getppid()


# ---- fix round 1 ------------------------------------------------------------------


def test_foreign_origin_refused_on_get(client: TestClient) -> None:
    assert client.get("/api/runs", headers={**AUTH, "Origin": "https://evil.example"}).status_code == 403
    assert client.get("/events", headers={**AUTH, "Origin": "http://localhost:9999"}).status_code == 403
    assert client.get("/healthz", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/runs", headers={**AUTH, "Origin": BASE}).status_code == 200


@pytest.mark.anyio
async def test_sse_stalled_client_is_dropped(svc, world) -> None:
    await svc.sync()
    started = anyio.Event()

    async def receive():
        await anyio.sleep_forever()

    async def send(msg):
        if msg["type"] == "http.response.start":
            started.set()
            return
        await anyio.sleep_forever()  # the client never reads

    scope = {"type": "http", "method": "GET", "path": "/events", "headers": [],
             "query_string": f"runs={world.train}".encode()}
    with anyio.fail_after(3):
        await EventStream(svc, keepalive_s=0.05, send_timeout_s=0.2)(scope, receive, send)
    assert started.is_set()
    assert world.train not in svc._consumers  # the service subscription was closed


@pytest.mark.anyio
async def test_sse_drops_duplicates_at_handoff() -> None:
    from datetime import UTC, datetime

    from credit_mcp.models import LocalEvent

    NOW = datetime(2026, 10, 30, 15, 40, tzinfo=UTC)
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


def test_approvals_need_the_browser_session(client: TestClient, world, hpc) -> None:
    assert client.get(f"/api/runs/{world.train}", headers=AUTH).status_code == 200
    # The token may ask (that is how a stdio credit-mcp queues an action)...
    asked = client.post("/api/approvals", headers=AUTH, json={"action": "cancel_run", "args": {"run_id": world.train}})
    aid = asked.json()["approval_id"]
    assert asked.status_code == 200 and asked.json()["state"] == "pending"
    assert [x["approval_id"] for x in client.get("/api/approvals?states=pending", headers=AUTH).json()] == [aid]
    # ...but not approve.
    r = client.post(f"/api/approvals/{aid}/approve", headers=AUTH, json={})
    assert r.status_code == 403 and client.get(f"/api/approvals/{aid}", headers=AUTH).json()["state"] == "pending"
    assert client.post(f"/api/approvals/{aid}/sideways", headers=AUTH).status_code in (400, 403)
    assert not hpc.run_json(world.train)["cancelled"]
    browser_session(client)
    r = client.post(f"/api/approvals/{aid}/approve", json={})
    assert r.status_code == 200 and r.json()["state"] == "done"
    assert hpc.run_json(world.train)["cancelled"]["scope"] == "all"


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


def test_gui_served_with_csp(service, gui) -> None:
    with TestClient(create_app(service, TOKEN, port=PORT, gui_dir=gui), base_url=BASE) as c:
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


def test_gui_is_open_but_its_data_needs_auth(service, gui) -> None:
    # The page and its assets hold no data: they load without a session and show the login form when /api says 401.
    with TestClient(create_app(service, TOKEN, port=PORT, gui_dir=gui), base_url=BASE) as c:
        page = c.get("/")
        assert page.status_code == 200 and "/assets/" in page.text
        assert page.headers["content-security-policy"] == GUI_CSP
        assert c.get("/assets/index-abc.js").status_code == 200
        assert c.get("/api/runs").json()["error"]["code"] == "unauthorized"  # the API still answers in JSON
        assert c.get("/events").status_code == 401
        assert c.get("/api/session").json() == {"logged_in": False, "hosts": []}  # no inproc host here


def test_without_a_build_the_page_says_how_to_log_in(service, tmp_path) -> None:
    with TestClient(create_app(service, TOKEN, port=PORT, gui_dir=tmp_path / "none"), base_url=BASE) as c:
        page = c.get("/")
        assert page.status_code == 401 and "credit-studio printed" in page.text and "/login-link" not in page.text


def test_without_a_build_the_placeholder_is_served(service, tmp_path) -> None:
    with TestClient(create_app(service, TOKEN, port=PORT, gui_dir=tmp_path / "none"), base_url=BASE) as c:
        page = c.get("/", headers=AUTH)
        assert page.status_code == 200 and "npm run build" in page.text and "cmd/credit-gui" in page.text
        assert "/api/login-link" in page.text and TOKEN not in page.text
        assert c.get("/assets/index.js", headers=AUTH).status_code == 404


def test_start_passes_a_typed_confirmation_from_the_session_only(client: TestClient, world, hpc) -> None:
    plan = client.post("/api/plans", json={"kind": "train", "config": world.cfg, "cluster": "derecho"},
                       headers=AUTH).json()
    r = client.post(f"/api/plans/{plan['plan_id']}/start", headers=AUTH, json={"confirm_gpu_hours": 56})
    assert r.status_code == 403  # the token can't spend, typed confirmation or not
    browser_session(client)
    assert client.post(f"/api/plans/{plan['plan_id']}/start", json={"confirm_gpu_hours": 56}).status_code == 200
    assert [s.get("confirm_gpu_hours") for s in submitted(hpc)] == [56.0]  # sent with the submit
    bad = client.post("/api/plans/plan-x/start", json={"confirm_gpu_hours": "lots"})
    assert bad.status_code == 400
