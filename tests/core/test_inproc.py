"""S2 / CONTRACTS "inproc": the in-process SSH session, its login state machine, and delegation to the studio.

The SSH server is asyncssh over ``socket.socketpair()`` (tests/core/ssh_server.py): no TCP port, no network.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys

import pytest

from credit_mcp.core.delegate import read_studio_info, studio_path, write_studio_info
from credit_mcp.core.inproc import InprocSSHTransport, InprocTransport, KnownHosts, parse_target
from credit_mcp.core.service import Service
from credit_mcp.core.settings import HostProfile, Settings, ensure_token
from credit_mcp.core.transport import SSHTransport, TransportError
from credit_mcp.service_api import ServiceError

from .ssh_server import (DUO, PASSWORD, SSHTestServer, remote_env, remote_importable, stub_drop, stub_echo_follow,
                         stub_sleepy)  # fmt: skip

pytestmark = pytest.mark.anyio
needs_remote = pytest.mark.skipif(not remote_importable(), reason="credit.remote (cmd/miles-credit) not importable")

HOST = "casper"


@pytest.fixture
async def server():
    s = SSHTestServer()
    try:
        yield s
    finally:
        await s.close()


@pytest.fixture
def rhome(tmp_path):
    h = tmp_path / "glade-home"
    h.mkdir()
    return h


def profile(rhome, **kw) -> HostProfile:
    return HostProfile(name=HOST, transport="inproc", ssh="u123@casper.hpc.example", python=sys.executable,
                       env=remote_env(rhome), **kw)  # fmt: skip


def transport(tmp_path, rhome, server, **kw) -> InprocSSHTransport:
    return InprocSSHTransport(profile(rhome), home=tmp_path / "mcp", connector=server.connector, **kw)


async def login(t: InprocSSHTransport, server: SSHTestServer, password: str = PASSWORD) -> dict:
    res = await t.begin_login()
    if res["state"] == "confirm_host_key":
        res = await t.continue_login(res["login_id"], trust_host_key=True)
    assert res["state"] == "prompt", res
    res = await t.continue_login(res["login_id"], responses=[password])
    if res["state"] == "prompt":
        res = await t.continue_login(res["login_id"], responses=[DUO])
    return res


# ---- login ---------------------------------------------------------------------------


def test_parse_target():
    assert parse_target("u@casper.hpc.ucar.edu") == ("u", "casper.hpc.ucar.edu", 22)
    # NCAR's login names are now user@ucar.edu: the host is after the last "@".
    assert parse_target("u@ucar.edu@casper.hpc.ucar.edu") == ("u@ucar.edu", "casper.hpc.ucar.edu", 22)
    assert parse_target("u@h:2222") == ("u", "h", 2222)
    assert parse_target("h") == (None, "h", 22)
    assert parse_target("u@[::1]:2200") == ("u", "::1", 2200)


async def test_full_login_host_key_then_prompts(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    assert not t.connected
    res = await t.begin_login()
    # The new host key is confirmed before any credential is asked for (or sent).
    assert res["state"] == "confirm_host_key" and res["prompts"] == []
    assert res["host_key"] == {"fingerprint": server.fingerprint, "type": "ssh-ed25519"}
    lid = res["login_id"]
    res = await t.continue_login(lid, trust_host_key=True)
    assert res["state"] == "prompt" and res["prompts"] == [{"prompt": "Password: ", "echo": False}]
    assert res["host_key"] is None and res["login_id"] == lid
    res = await t.continue_login(lid, responses=[PASSWORD])
    assert res["state"] == "prompt" and res["prompts"] == [{"prompt": "Passcode or option (1-1): ", "echo": True}]
    assert "Duo two-factor login" in res["instructions"]
    res = await t.continue_login(lid, responses=[DUO])
    assert res == {"login_id": lid, "state": "connected", "prompts": [], "instructions": "", "host_key": None}
    assert t.connected and server.usernames == ["u123"]
    st = await t.status()
    assert st.state == "connected" and st.master_age_s is not None and st.master_age_s >= 0
    # Host key stored in our own known_hosts, 0600.
    kh = tmp_path / "mcp" / "known_hosts"
    assert stat.S_IMODE(kh.stat().st_mode) == 0o600
    assert kh.read_text().startswith("casper.hpc.example ssh-ed25519 ")
    # The id is single use: the login is over.
    with pytest.raises(ServiceError) as e:
        await t.continue_login(lid, responses=["x"])
    assert e.value.code == "not_found"
    # A second login skips the host key step (already trusted).
    await t.logout()
    assert not t.connected and (await t.status()).state == "needs_login"
    res = await t.begin_login()
    assert res["state"] == "prompt"
    await t.logout()


async def test_refusal_before_any_prompt_shows_what_the_server_said(tmp_path, rhome, server):
    server.locked_out = True
    t = transport(tmp_path, rhome, server)
    res = await t.begin_login()
    res = await t.continue_login(res["login_id"], trust_host_key=True)
    assert res["state"] == "failed"
    assert "before asking for a password" in res["error"]
    assert "This machine, crlogin1, is currently locked out to normal users." in res["error"]
    assert not t.connected


async def test_a_node_that_refuses_before_any_prompt_is_skipped(tmp_path, rhome, server):
    # casper.hpc.ucar.edu has three addresses; crlogin1 (listed first) was locked out to normal users.
    server.locked_connects = 1
    seen: list[str] = []

    async def connector(host, port, timeout_s):
        seen.append(host)
        return await server.connector(host, port, timeout_s)

    async def resolver(host, port):
        return ["10.0.0.160", "10.0.0.161", "10.0.0.162"]

    t = InprocSSHTransport(profile(rhome), home=tmp_path / "mcp", connector=connector, resolver=resolver)
    res = await t.begin_login()
    res = await t.continue_login(res["login_id"], trust_host_key=True)
    assert res["state"] == "prompt" and res["instructions"] == ""  # the refusal text is not carried over
    res = await t.continue_login(res["login_id"], responses=[PASSWORD])
    res = await t.continue_login(res["login_id"], responses=[DUO])
    assert res["state"] == "connected" and t.connected
    assert seen == ["10.0.0.160", "10.0.0.161"]
    await t.logout()


async def test_every_node_refusing_says_so(tmp_path, rhome, server):
    server.locked_out = True

    async def resolver(host, port):
        return ["10.0.0.160", "10.0.0.161", "10.0.0.162"]

    t = InprocSSHTransport(profile(rhome), home=tmp_path / "mcp", connector=server.connector, resolver=resolver)
    res = await t.begin_login()
    res = await t.continue_login(res["login_id"], trust_host_key=True)
    assert res["state"] == "failed" and res["error"].startswith("All 3 login nodes of casper refused")
    assert server.connects == 3


async def test_a_failure_after_a_prompt_does_not_try_other_nodes(tmp_path, rhome, server):
    seen: list[str] = []

    async def connector(host, port, timeout_s):
        seen.append(host)
        return await server.connector(host, port, timeout_s)

    async def resolver(host, port):
        return ["10.0.0.160", "10.0.0.161"]

    t = InprocSSHTransport(profile(rhome), home=tmp_path / "mcp", connector=connector, resolver=resolver)
    res = await t.begin_login()
    res = await t.continue_login(res["login_id"], trust_host_key=True)
    res = await t.continue_login(res["login_id"], responses=["wrong"])
    assert res["state"] == "failed" and "Authentication to casper failed" in res["error"]
    assert seen == ["10.0.0.160"]  # a wrong password is never replayed against another node


async def test_wrong_password_fails_without_leaking(tmp_path, rhome, server, caplog):
    caplog.set_level(logging.DEBUG)
    secret = "s3cret-WRONG-pa55word"
    t = transport(tmp_path, rhome, server)
    res = await t.begin_login()
    res = await t.continue_login(res["login_id"], trust_host_key=True)
    res = await t.continue_login(res["login_id"], responses=[secret])
    assert res["state"] == "failed" and "Authentication to casper failed" in res["error"]
    assert not t.connected
    blob = json.dumps(res) + caplog.text + "".join(str(r.args) for r in caplog.records)
    assert secret not in blob
    with pytest.raises(ServiceError) as e:  # one failure ends the login id
        await t.continue_login(res["login_id"], responses=[PASSWORD])
    assert e.value.code == "not_found" and secret not in str(e.value) and secret not in repr(e.value.data)
    # Nothing on disk holds it either.
    for p in (tmp_path / "mcp").rglob("*"):
        if p.is_file():
            assert secret not in p.read_text(errors="replace")
    with pytest.raises(TransportError) as te:
        await t.call("hello", {})
    assert te.value.kind == "needs_login" and secret not in te.value.message


async def test_password_auth_fallback(tmp_path, rhome):
    server = SSHTestServer(password_only=True)
    try:
        t = transport(tmp_path, rhome, server)
        res = await t.begin_login()
        res = await t.continue_login(res["login_id"], trust_host_key=True)
        assert res["prompts"] == [{"prompt": "Password: ", "echo": False}]
        res = await t.continue_login(res["login_id"], responses=[PASSWORD])
        assert res["state"] == "connected"
        await t.logout()
    finally:
        await server.close()


async def test_changed_host_key_is_refused(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    assert (await login(t, server))["state"] == "connected"
    await t.logout()
    before = (tmp_path / "mcp" / "known_hosts").read_text()
    server.rotate_key()
    res = await t.begin_login()
    assert res["state"] == "failed" and "CHANGED" in res["error"] and server.fingerprint in res["error"]
    assert "known_hosts" in res["error"]
    assert (tmp_path / "mcp" / "known_hosts").read_text() == before  # never auto-accepted
    assert not t.connected


async def test_untrusted_host_key_sends_nothing(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    res = await t.begin_login()
    res = await t.continue_login(res["login_id"], trust_host_key=False)
    assert res["state"] == "failed" and "not trusted" in res["error"]
    assert not (tmp_path / "mcp" / "known_hosts").exists()


async def test_login_id_expires(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server, login_ttl_s=0.5)
    res = await t.begin_login()
    assert res["state"] == "confirm_host_key"
    await asyncio.sleep(0.8)
    with pytest.raises(ServiceError) as e:
        await t.continue_login(res["login_id"], trust_host_key=True)
    assert e.value.code == "not_found"
    assert not t.connected and not t._logins


async def test_wrong_number_of_responses_is_rejected_not_failed(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    res = await t.begin_login()
    res = await t.continue_login(res["login_id"], trust_host_key=True)
    with pytest.raises(ServiceError) as e:
        await t.continue_login(res["login_id"], responses=[PASSWORD, "extra"])
    assert e.value.code == "bad_request" and PASSWORD not in e.value.message
    res = await t.continue_login(res["login_id"], responses=[PASSWORD])  # still usable
    assert res["state"] == "prompt"
    res = await t.continue_login(res["login_id"], responses=[DUO])
    assert res["state"] == "connected"
    await t.logout()


# ---- verbs over the session ------------------------------------------------------------


async def test_no_session_is_needs_login(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    with pytest.raises(TransportError) as e:
        await t.call("hello", {})
    assert e.value.kind == "needs_login" and "in CREDIT Studio" in e.value.message
    st = await t.status()
    assert st.state == "needs_login" and st.login_command is None
    assert st.login_hint == "Connect to casper in CREDIT Studio (Connect, in its top bar)"


async def test_remote_command_matches_ssh_transport(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    p = profile(rhome)
    p.env["WEIRD"] = "a b;$(rm -rf /)"
    t.profile = p
    ssh = SSHTransport(HostProfile(name=HOST, transport="ssh", ssh="casper", python=p.python, env=p.env))
    assert t.remote_command("hello") == ssh.remote_command("hello")
    assert t.remote_command("hello").startswith("env ")


@needs_remote
async def test_hello_and_sync_over_session(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    await login(t, server)
    resp = await t.call("hello", {}, timeout_s=60)
    assert resp["ok"] and resp["result"]["protocol"] == 1
    assert server.commands[-1] == t.remote_command("hello")
    resp = await t.call("sync", {"ledger_offset": 0, "runs": {}, "scheduler": False}, timeout_s=60)
    assert resp["ok"] and "ledger" in json.dumps(resp["result"])
    await t.logout()


@needs_remote
async def test_real_follow_stream(tmp_path, rhome, server):
    t = transport(tmp_path, rhome, server)
    await login(t, server)
    st = await t.open_stream("follow")
    await st.send({"runs": {}, "interval_s": 0.2, "log_tail_bytes": 1024})
    first = await asyncio.wait_for(st.readline(), 30)
    assert first["type"] == "hello" and first["protocol"] == 1
    await st.close(timeout_s=10)
    assert st.returncode == 0
    await t.logout()


async def test_follow_streaming_frames(tmp_path, rhome, server):
    server.stubs["follow"] = stub_echo_follow
    t = transport(tmp_path, rhome, server)
    await login(t, server)
    st = await t.open_stream("follow")
    assert (await st.readline())["type"] == "hello"
    for i in range(3):
        await st.send({"add": {f"r{i}": None}})
        fr = await asyncio.wait_for(st.readline(), 5)
        assert fr == {"type": "frame", "n": i + 1, "got": {"add": {f"r{i}": None}}}
    await st.close()
    assert st.returncode == 0
    await t.logout()


async def test_timeout_closes_the_channel(tmp_path, rhome, server):
    server.stubs["sleepy"] = stub_sleepy
    t = transport(tmp_path, rhome, server)
    await login(t, server)
    with pytest.raises(TransportError) as e:
        await t.call("sleepy", {}, timeout_s=0.3)
    assert e.value.kind == "timeout"
    await asyncio.wait_for(server.channel_closed.wait(), 5)  # the server saw the channel go away
    assert t.connected  # the session itself survives a slow verb
    await t.logout()


async def test_dropped_connection_unreachable_then_needs_login(tmp_path, rhome, server):
    server.stubs["drop"] = stub_drop
    t = transport(tmp_path, rhome, server)
    await login(t, server)
    with pytest.raises(TransportError) as e:
        await t.call("drop", {}, timeout_s=10)
    assert e.value.kind == "unreachable"
    assert not t.connected
    with pytest.raises(TransportError) as e:
        await t.call("hello", {}, timeout_s=10)
    assert e.value.kind == "needs_login" and "lost" in e.value.message
    st = await t.status()
    assert st.state == "needs_login" and "lost" in st.detail


async def test_known_hosts_file(tmp_path):
    import asyncssh

    kh = KnownHosts(tmp_path / "known_hosts")
    k1 = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
    assert kh.lookup("h") == []
    kh.add("h", k1)
    kh.add("[h]:2222", asyncssh.generate_private_key("ssh-ed25519").convert_to_public())
    assert kh.lookup("h") == [k1] and len(kh.lookup("[h]:2222")) == 1
    assert stat.S_IMODE((tmp_path / "known_hosts").stat().st_mode) == 0o600


# ---- Service wiring -----------------------------------------------------------------------


def make_settings(tmp_path, rhome) -> Settings:
    s = Settings(home=tmp_path / "mcp")
    s.hosts[HOST] = profile(rhome)
    s.default_host = HOST
    return s


async def test_service_login_owner_only(tmp_path, rhome, server):
    owner = Service(settings=make_settings(tmp_path, rhome), ssh_connector=server.connector, auto_sync=False,
                    owner=True)  # fmt: skip
    other = Service(settings=make_settings(tmp_path, rhome), auto_sync=False, owner=False)
    async with owner, other:
        assert isinstance(owner.transports[HOST], InprocTransport)
        with pytest.raises(ServiceError) as e:
            await other.begin_login(HOST)
        assert e.value.code == "unsupported" and e.value.message == "log in from CREDIT Studio"
        with pytest.raises(ServiceError) as e:
            await other.logout(HOST)
        assert e.value.code == "unsupported"
        st = (await owner.connection_status(HOST))[0]
        assert st.state == "needs_login" and st.login_command is None and "credit-studio" in st.login_hint
        res = await owner.begin_login(HOST)
        res = await owner.continue_login(HOST, res["login_id"], trust_host_key=True)
        res = await owner.continue_login(HOST, res["login_id"], responses=[PASSWORD])
        res = await owner.continue_login(HOST, res["login_id"], responses=[DUO])
        assert res["state"] == "connected"
        st = (await owner.connection_status(HOST))[0]
        assert st.state == "connected" and st.master_age_s is not None
        assert [h.name for h in owner.hosts()] == [HOST]
        await owner.logout(HOST)
        assert (await owner.connection_status(HOST))[0].state == "needs_login"


async def test_service_remote_call_rules(tmp_path, rhome, server):
    server.stubs["hello"] = _stub_hello
    owner = Service(settings=make_settings(tmp_path, rhome), ssh_connector=server.connector, auto_sync=False,
                    owner=True)  # fmt: skip
    async with owner:
        with pytest.raises(ServiceError) as e:
            await owner.remote_call(HOST, "hello", {})
        assert e.value.code == "needs_login" and e.value.data["login_command"] is None
        assert e.value.data["login_hint"].startswith("Connect to casper in CREDIT Studio")  # the studio's side
        for bad in ("../x", "hello; rm -rf ~", "", "Hello"):
            with pytest.raises(ServiceError) as e:
                await owner.remote_call(HOST, bad, {})
            assert e.value.code == "bad_request"
        with pytest.raises(ServiceError) as e:
            await owner.remote_call(HOST, "follow", {})
        assert e.value.code == "unsupported"
        await login(owner.transports[HOST].session, server)
        resp = await owner.remote_call(HOST, "hello", {"x": 1}, timeout_s=10)
        assert resp == {"ok": True, "result": {"protocol": 1, "got": {"x": 1}}}


async def _stub_hello(server, process):
    req = json.loads(await process.stdin.read())
    process.stdout.write("\x1eCREDIT\x1e" + json.dumps({"ok": True, "result": {"protocol": 1, "got": req}}) + "\n")
    process.exit(0)


async def test_no_studio_needs_login_with_hint(tmp_path, rhome):
    svc = Service(settings=make_settings(tmp_path, rhome), auto_sync=False, owner=False)
    async with svc:
        with pytest.raises(ServiceError) as e:
            await svc.describe_system()
        err = e.value
        assert err.code == "needs_login" and err.data["login_command"] is None
        assert err.data["login_hint"] == "Open CREDIT Studio (run: credit-studio) and connect to casper"
        st = (await svc.connection_status())[0]
        assert st.state == "needs_login" and st.login_hint == err.data["login_hint"]
        # The lone owner (a stdio credit-mcp nobody logged in) gives the same answer; it never dials SSH itself.
    lone = Service(settings=make_settings(tmp_path, rhome), auto_sync=False, owner=True)
    async with lone:
        with pytest.raises(ServiceError) as e:
            await lone.describe_system()
        assert e.value.code == "needs_login" and e.value.data["login_hint"]


async def test_stale_studio_file_is_ignored(tmp_path, rhome):
    home = tmp_path / "mcp"
    ensure_token(home)
    write_studio_info(home, "http://127.0.0.1:1", pid=2**22 + 12345)  # no such process
    assert read_studio_info(home) is None
    svc = Service(settings=make_settings(tmp_path, rhome), auto_sync=False, owner=False)
    async with svc:
        with pytest.raises(ServiceError) as e:
            await svc.describe_system()
        assert e.value.code == "needs_login"


async def test_stdio_owner_hands_ownership_to_studio(tmp_path, rhome, monkeypatch):
    import credit_mcp.core.service as service_mod

    monkeypatch.setattr(service_mod, "STUDIO_WATCH_S", 0.05)
    svc = Service(settings=make_settings(tmp_path, rhome), auto_sync=False)  # takes the owner lock
    async with svc:
        assert svc.is_owner
        write_studio_info(tmp_path / "mcp", "http://127.0.0.1:1", pid=os.getppid())  # a live "studio"
        for _ in range(100):
            if not svc.is_owner:
                break
            await asyncio.sleep(0.02)
        assert not svc.is_owner and svc._lock_fd is None
    assert studio_path(tmp_path / "mcp").exists()
