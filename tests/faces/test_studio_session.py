"""S2 / CONTRACTS "inproc" on the HTTP side: login endpoints, /api/remote delegation, studio.json.

Everything runs in one event loop through httpx2's ASGI transport (no port is bound).
"""

from __future__ import annotations

import json
import os
import stat
import sys

import httpx2
import pytest
from starlette.testclient import TestClient

from credit_mcp.core.delegate import read_studio_info, studio_path
from credit_mcp.core.service import Service
from credit_mcp.core.settings import HostProfile, Settings, ensure_token
from credit_mcp.faces.http_app import create_app
from credit_mcp.service_api import ServiceError

from ..conftest import make_service
from ..core.ssh_server import DUO, PASSWORD, SSHTestServer, remote_env, remote_importable

pytestmark = pytest.mark.anyio

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
HOST = "casper"


def settings(home, rhome) -> Settings:
    s = Settings(home=home)
    s.hosts[HOST] = HostProfile(name=HOST, transport="inproc", ssh="u123@casper.hpc.example", python=sys.executable,
                                env=remote_env(rhome))  # fmt: skip
    s.default_host = HOST
    return s


@pytest.fixture
async def server():
    s = SSHTestServer()
    try:
        yield s
    finally:
        await s.close()


@pytest.fixture
def env(tmp_path):
    home, rhome = tmp_path / "mcp", tmp_path / "glade-home"
    rhome.mkdir()
    token = ensure_token(home)
    return {"home": home, "rhome": rhome, "token": token, "auth": {"Authorization": f"Bearer {token}"}}


def asgi_client(app, timeout: float = 30.0) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE, timeout=timeout)


async def browser(c: httpx2.AsyncClient, app) -> None:
    """A browser session: the one-time /login link sets the session cookie (S4: only a session may log in)."""
    r = await c.get(f"/login?t={app.state.login_codes.issue()}")
    assert r.status_code == 200 and c.cookies.get("credit_studio")


async def http_login(c: httpx2.AsyncClient, app, password: str = PASSWORD) -> dict:
    await browser(c, app)
    r = await c.post(f"/api/hosts/{HOST}/login")
    assert r.status_code == 200, r.text
    res = r.json()
    lid = res["login_id"]
    steps = []
    while res["state"] in ("confirm_host_key", "prompt"):
        if res["state"] == "confirm_host_key":
            body = {"trust_host_key": True}
        else:
            body = {"responses": [password if not p["echo"] else DUO for p in res["prompts"]]}
        r = await c.post(f"/api/hosts/{HOST}/login/{lid}", json=body)
        assert r.status_code == 200, r.text
        assert password not in r.text
        res = r.json()
        steps.append(res["state"])
    return res


# ---- studio.json -----------------------------------------------------------------------


async def test_studio_json_lifecycle(env, server):
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    path = studio_path(env["home"])
    assert not path.exists()
    async with app.router.lifespan_context(app):
        assert owner.studio and owner.is_owner
        info = json.loads(path.read_text())
        assert info["url"] == BASE and info["pid"] == os.getpid() and info["started"]
        assert owner.studio_url == f"http://localhost:{PORT}"  # links people open (approve_url) use localhost
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert read_studio_info(env["home"]) == info
        assert env["token"] not in path.read_text()
    assert not path.exists()


def test_studio_file_goes_to_the_service_home(tmp_path, monkeypatch, hpc):
    monkeypatch.setenv("CREDIT_MCP_HOME", str(tmp_path))
    service = make_service(tmp_path, hpc)
    with TestClient(create_app(service, "tok-0123456789", port=PORT), base_url=BASE):
        assert studio_path(service.home).exists() and service.home != tmp_path
        assert not (tmp_path / "studio.json").exists()
    assert not studio_path(service.home).exists()


# ---- login endpoints: auth and hygiene ---------------------------------------------------------


TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(tmp_path, hpc):
    with TestClient(create_app(make_service(tmp_path, hpc), TOKEN, port=PORT), base_url=BASE,
                    follow_redirects=False) as c:
        yield c


@pytest.mark.parametrize("path", [f"/api/hosts/{HOST}/login", f"/api/hosts/{HOST}/login/login-fake",
                                  f"/api/hosts/{HOST}/logout", f"/api/remote/{HOST}"])  # fmt: skip
def test_login_endpoints_need_auth(client, path):
    assert client.post(path, json={}).status_code == 401
    assert client.post(path, json={}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post(path, json={}, headers={**AUTH, "Origin": "https://evil.example"}).status_code == 403
    assert client.post(path, json={}, headers={**AUTH, "Host": "evil.example:8765"}).status_code == 421


def browser_session(client) -> None:
    r = client.get(f"/login?t={client.app.state.login_codes.issue()}")
    assert r.status_code == 200


async def test_login_endpoints_with_auth(env, server):
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    auth = env["auth"]
    async with app.router.lifespan_context(app), asgi_client(app) as c:
        r = await c.post(f"/api/hosts/{HOST}/login", headers={**auth, "Origin": BASE})
        assert r.status_code == 403 and r.json()["error"]["code"] == "approval_required"  # the token can't log in (S4)
        c.cookies.set("credit_studio", env["token"])  # nor pass as a browser session
        assert (await c.post(f"/api/hosts/{HOST}/login", headers={"Origin": BASE})).status_code == 401
        c.cookies.clear()
        await browser(c, app)  # the Connect dialog's session
        r = await c.post(f"/api/hosts/{HOST}/login", headers={"Origin": BASE})
        assert r.status_code == 200 and r.json()["state"] == "confirm_host_key"  # a fresh home knows no host key
        r = await c.post(f"/api/hosts/{HOST}/login/{r.json()['login_id']}", json={"trust_host_key": True})
        assert r.status_code == 200 and r.json()["state"] == "prompt"
        assert (await c.post(f"/api/hosts/{HOST}/login/other", json={"responses": ["pw"]})).status_code == 404
        assert (await c.post(f"/api/hosts/{HOST}/logout")).json() == {"ok": True}
        r = await c.post(f"/api/remote/{HOST}", json={"verb": "hello", "request": {}})
        assert r.status_code == 503 and r.json()["error"]["code"] == "needs_login"


def test_login_body_errors_never_echo_input(client):
    browser_session(client)
    secret = "hunter2-very-secret"
    for body in ({"responses": [secret, 5]}, {"responses": secret}, {"responses": [secret], "trust_host_key": secret},
                 [secret]):  # fmt: skip
        r = client.post(f"/api/hosts/{HOST}/login/login-fake", json=body)
        assert r.status_code == 400 and secret not in r.text
    r = client.post(f"/api/hosts/{HOST}/login/login-fake", headers={"Content-Type": "application/json"},
                    content=b'{"responses": ["' + secret.encode() + b'"')  # broken JSON
    assert r.status_code == 400 and secret not in r.text


# ---- the real thing: login over HTTP, then delegation -----------------------------------------


async def test_http_login_with_real_session(env, server, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    async with app.router.lifespan_context(app), asgi_client(app) as c:
        r = await c.post(f"/api/hosts/{HOST}/login", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401
        res = await http_login(c, app)
        assert res["state"] == "connected"
        r = await c.get("/api/connection", headers=env["auth"])
        st = r.json()[0]
        assert st["state"] == "connected" and st["transport"] == "inproc" and st["master_age_s"] is not None
        async with asgi_client(app) as token_only:  # no browser session: the token can't log anyone out
            r = await token_only.post(f"/api/hosts/{HOST}/logout", headers=env["auth"])
            assert r.status_code == 403
        r = await c.post(f"/api/hosts/{HOST}/logout")
        assert r.json() == {"ok": True}
        r = await c.get("/api/connection", headers=env["auth"])
        assert r.json()[0]["state"] == "needs_login"
        # Wrong password over HTTP: failed, no echo.
        res = await http_login(c, app, password="nope-WRONG-secret")
        assert res["state"] == "failed" and "nope-WRONG-secret" not in json.dumps(res)
    assert PASSWORD not in caplog.text and "nope-WRONG-secret" not in caplog.text


# ---- logging in to the studio with an HPC login (CONTRACTS "Logging in to CREDIT Studio") ------------------------


def trust_key(env, server) -> None:
    """The host key as an earlier Connect (from a session) left it: a fresh login never trusts a new key."""
    from credit_mcp.core.inproc import KnownHosts

    KnownHosts(env["home"] / "known_hosts").add("casper.hpc.example", server.key)


async def session_login(c: httpx2.AsyncClient, password: str = PASSWORD) -> tuple[dict, list[httpx2.Response]]:
    """Log a browser in to the studio with the host's prompts, no link. Returns the last step and every response."""
    r = await c.post(f"/api/session/{HOST}/login", headers={"Origin": BASE})
    assert r.status_code == 200, r.text
    rs, res = [r], r.json()
    while res["state"] == "prompt":
        body = {"responses": [password if not p["echo"] else DUO for p in res["prompts"]]}
        r = await c.post(f"/api/session/{HOST}/login/{res['login_id']}", json=body, headers={"Origin": BASE})
        assert r.status_code == 200, r.text
        rs.append(r)
        res = r.json()
    return res, rs


async def test_an_hpc_login_logs_the_browser_in(env, server, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    trust_key(env, server)
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    async with app.router.lifespan_context(app), asgi_client(app) as c:
        assert (await c.get("/api/session")).json() == {"logged_in": False, "hosts": [HOST]}
        assert (await c.get("/api/runs")).status_code == 401
        res, rs = await session_login(c)
        assert res["state"] == "connected" and "verified" not in res
        assert [bool(r.cookies.get("credit_studio")) for r in rs] == [False] * (len(rs) - 1) + [True]
        assert all(PASSWORD not in r.text for r in rs)
        assert (await c.get("/api/session")).json() == {"logged_in": True, "hosts": [HOST]}
        assert (await c.get("/api/runs")).status_code == 200  # the cookie is a full session
        r = await c.get("/api/connection")
        assert r.json()[0]["state"] == "connected"  # and the host is connected too: one step for both
        acts = (await c.get("/api/activity")).json()["entries"]
        assert any(a["kind"] == "studio.login" for a in acts)
    assert PASSWORD not in caplog.text


async def test_a_connected_host_still_asks_and_a_wrong_password_gets_nothing(env, server):
    trust_key(env, server)
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    async with app.router.lifespan_context(app), asgi_client(app) as person:
        assert (await http_login(person, app))["state"] == "connected"
        conns = len(server.conns)
        # Someone else on this machine, with the token but not the password: the open session is no shortcut.
        async with asgi_client(app) as other:
            r = await other.post(f"/api/session/{HOST}/login", headers=env["auth"])
            assert r.json()["state"] == "prompt"  # asks again, although casper is connected
            res, rs = await session_login(other, password="nope-WRONG-secret")
            assert res["state"] == "failed" and not other.cookies.get("credit_studio")
            assert (await other.get("/api/runs")).status_code == 401
            assert all("nope-WRONG-secret" not in r.text for r in rs)
        assert len(server.conns) > conns  # a new SSH login really ran
        # The person's own host session is untouched by the failed one.
        assert (await person.get("/api/connection")).json()[0]["state"] == "connected"
        # A correct one while connected: logs this browser in, keeps the host's existing session.
        async with asgi_client(app) as second:
            res, _ = await session_login(second)
            assert res["state"] == "connected" and (await second.get("/api/runs")).status_code == 200
        assert (await person.get("/api/connection")).json()[0]["state"] == "connected"


async def test_a_new_host_key_is_never_trusted_without_a_session(env, server):
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    async with app.router.lifespan_context(app), asgi_client(app) as c:
        res = (await c.post(f"/api/session/{HOST}/login")).json()
        assert res["state"] == "failed" and "host key" in res["error"] and "one-time link" in res["error"]
        # It failed at the first step: no prompt was shown, so no credential could be sent.
        assert not (env["home"] / "known_hosts").exists()


async def test_a_server_that_asks_nothing_logs_no_browser_in(env, server):
    trust_key(env, server)
    server.no_auth = True
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    async with app.router.lifespan_context(app), asgi_client(app) as c:
        r = await c.post(f"/api/session/{HOST}/login")
        res = r.json()
        assert res["state"] == "failed" and "without asking" in res["error"]
        assert not r.cookies.get("credit_studio") and (await c.get("/api/runs")).status_code == 401


async def test_without_a_session_the_studios_own_connect_cant_be_continued_or_cancelled(env, server):
    trust_key(env, server)
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False)
    app = create_app(owner, env["token"], port=PORT)
    async with app.router.lifespan_context(app), asgi_client(app) as person, asgi_client(app) as other:
        await browser(person, app)
        res = (await person.post(f"/api/hosts/{HOST}/login")).json()
        assert res["state"] == "prompt"
        lid = res["login_id"]
        r = await other.post(f"/api/session/{HOST}/login/{lid}", json={"responses": [PASSWORD]})
        assert r.status_code == 404  # not a fresh login: no session, no answering it
        assert (await other.post(f"/api/session/{HOST}/login")).json()["state"] == "prompt"
        # The person's Connect wasn't superseded by the other one's sign-in.
        await person.post(f"/api/hosts/{HOST}/login/{lid}", json={"responses": [PASSWORD]})
        r = await person.post(f"/api/hosts/{HOST}/login/{lid}", json={"responses": [DUO]})
        assert r.json()["state"] == "connected"


@pytest.mark.skipif(not remote_importable(), reason="credit.remote (cmd/miles-credit) not importable")
async def test_delegation_through_studio(env, server):
    """A non-owner stdio Service → the studio's /api/remote → the owner's in-process session → credit.remote."""
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False,
                    owner=True)  # fmt: skip
    app = create_app(owner, env["token"], port=PORT)
    stdio = Service(settings=settings(env["home"], env["rhome"]), auto_sync=False, owner=False,
                    studio_client_factory=lambda timeout: asgi_client(app, timeout))  # fmt: skip
    async with app.router.lifespan_context(app), asgi_client(app) as c, stdio:
        # Studio up, nobody connected: the studio's own needs_login comes back through delegation.
        with pytest.raises(ServiceError) as e:
            await stdio.describe_system()
        assert e.value.code == "needs_login" and e.value.data["login_hint"] and e.value.data["login_command"] is None
        st = (await stdio.connection_status())[0]
        assert st.state == "needs_login"
        # The stdio process cannot log in itself.
        with pytest.raises(ServiceError) as e:
            await stdio.begin_login(HOST)
        assert e.value.code == "unsupported"
        assert (await http_login(c, app))["state"] == "connected"
        n = len(server.commands)
        info = await stdio.describe_system()
        assert info["protocol"] == 1 and info["host_profile"]["transport"] == "inproc"
        assert len(server.commands) == n + 1  # exactly one verb, run by the studio's session
        reports = await stdio.sync()
        assert reports and reports[0].host == HOST
        st = (await stdio.connection_status())[0]
        assert st.state == "connected" and "through CREDIT Studio" in st.detail and st.master_age_s is not None
        # Verb errors keep their code through the studio.
        with pytest.raises(ServiceError) as e:
            await stdio.read_file("/etc/passwd")
        assert e.value.code == "forbidden_path"
        # The studio's session drops: delegation reports it like a local session would.
        await owner.logout(HOST)
        with pytest.raises(ServiceError) as e:
            await stdio.describe_system()
        assert e.value.code == "needs_login"
    # Studio gone (studio.json removed): needs_login with the hint, without any network attempt.
    assert not studio_path(env["home"]).exists()
    async with stdio:
        with pytest.raises(ServiceError) as e:
            await stdio.describe_system()
        assert e.value.code == "needs_login" and "credit-studio" in e.value.data["login_hint"]


async def test_remote_endpoint_maps_unreachable(env, server):
    from tests.core.ssh_server import stub_sleepy

    server.stubs["sleepy"] = stub_sleepy
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False,
                    owner=True)  # fmt: skip
    app = create_app(owner, env["token"], port=PORT)
    async with app.router.lifespan_context(app), asgi_client(app) as c:
        await http_login(c, app)
        r = await c.post(f"/api/remote/{HOST}", headers=env["auth"],
                         json={"verb": "sleepy", "request": {}, "timeout_s": 1})  # fmt: skip
        assert r.status_code == 503
        err = r.json()["error"]
        assert err["code"] == "unreachable" and err["data"]["kind"] == "timeout"
        r = await c.post(f"/api/remote/{HOST}", headers=env["auth"], json={"verb": "follow"})
        assert r.status_code == 501


async def test_mcp_tools_show_login_hint(env):
    """What Claude sees from a stdio credit-mcp when no studio is connected (CONTRACTS "Delegation to the studio")."""
    from mcp.client import Client

    from credit_mcp.faces.mcp_server import build_server

    stdio = Service(settings=settings(env["home"], env["rhome"]), auto_sync=False, owner=False)
    async with stdio, Client(build_server(stdio)) as c:
        r = await c.call_tool("connection_status", {})
        assert not r.is_error
        host = r.structured_content["hosts"][0]
        assert host["state"] == "needs_login" and host["login_command"] is None
        assert host["login_hint"] == "Open CREDIT Studio (run: credit-studio) and connect to casper"
        assert host["transport"] == "inproc"
        r = await c.call_tool("list_examples", {})
        assert r.is_error
        err = r.structured_content["error"]
        assert err["code"] == "needs_login" and err["login_command"] is None
        assert err["data"]["login_hint"].startswith("Open CREDIT Studio")
        assert "credit-studio" in r.content[0].text


@pytest.mark.skipif(not remote_importable(), reason="credit.remote (cmd/miles-credit) not importable")
async def test_claude_asks_the_studio_approves(env, server):
    """S4 end to end: the stdio MCP server can't write through the studio's token; it queues an approval, a person
    approves it in the browser session, and the studio's own session does the write."""
    import asyncio

    from mcp.client import Client

    from credit_mcp.faces.mcp_server import build_server

    cfg = env["rhome"] / "exp.yml"
    cfg.write_text("trainer:\n  num_epoch: 2\n")
    owner = Service(settings=settings(env["home"], env["rhome"]), ssh_connector=server.connector, auto_sync=False,
                    owner=True)  # fmt: skip
    app = create_app(owner, env["token"], port=PORT)
    stdio = Service(settings=settings(env["home"], env["rhome"]), auto_sync=False, owner=False,
                    studio_client_factory=lambda timeout: asgi_client(app, timeout))  # fmt: skip
    async with app.router.lifespan_context(app), asgi_client(app) as c, stdio, Client(build_server(stdio)) as mcp:
        assert (await http_login(c, app))["state"] == "connected"
        # The token alone can't write, even through the raw verb endpoint.
        with pytest.raises(ServiceError) as e:
            await stdio._remote(HOST).write(str(cfg), "x: 1\n", if_sha256=None)
        assert e.value.code == "approval_required"
        call = asyncio.create_task(mcp.call_tool("edit_config", {
            "path": str(cfg), "ops": [{"op": "set", "path": "trainer.num_epoch", "value": 9}], "check": False}))
        for _ in range(100):
            pending = (await c.get("/api/approvals?states=pending")).json()
            if pending:
                break
            await asyncio.sleep(0.05)
        assert len(pending) == 1 and pending[0]["action"] == "edit_config"
        assert "+  num_epoch: 9" in pending[0]["summary"]["diff"] and "num_epoch: 2" in cfg.read_text()
        async with asgi_client(app) as token_only:  # the token can't approve
            r = await token_only.post(f"/api/approvals/{pending[0]['approval_id']}/approve", headers=env["auth"],
                                      json={})  # fmt: skip
            assert r.status_code == 403
        r = await c.post(f"/api/approvals/{pending[0]['approval_id']}/approve", json={})
        assert r.status_code == 200 and r.json()["state"] == "done", r.text
        res = await asyncio.wait_for(call, 30)
    assert not res.is_error, res.content[0].text
    assert "Wrote 1 edit" in res.content[0].text and "num_epoch: 9" in cfg.read_text()
