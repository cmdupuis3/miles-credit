"""Transports: sentinel framing, local subprocess verbs and streams, SSH argv / ControlPath / failure mapping."""

import os
import shlex
import stat
import sys
import textwrap

import pytest

from credit_mcp.core.remote import RemoteClient
from credit_mcp.core.settings import HostProfile
from credit_mcp.core.transport import LocalTransport, SSHTransport, TransportError, parse_response
from credit_mcp.service_api import ServiceError

pytestmark = pytest.mark.anyio

FAKE_REMOTE = textwrap.dedent('''
    import json, os, sys, time
    S = "\\x1eCREDIT\\x1e"
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    print("noise from .bashrc-like output")  # goes to stderr now
    verb = sys.argv[1]
    if verb == "follow":
        for line in sys.stdin:
            msg = json.loads(line)
            out.write(S + json.dumps({"type": "frame", "echo": msg}) + "\\n"); out.flush()
        sys.exit(0)
    req = json.loads(sys.stdin.read() or "{}")
    if verb == "crash":
        raise SystemExit(3)
    if verb == "slow":
        time.sleep(5)
    if verb == "fail":
        out.write(S + json.dumps({"ok": False, "protocol": 1, "error": {"code": "not_found", "message": "nope", "fix": "x"}}) + "\\n")
    else:
        out.write("junk {\\"ok\\": true}\\n")
        out.write(S + json.dumps({"ok": True, "protocol": 1, "result": {"verb": verb, "req": req, "argv0": sys.argv[0], "flags": sys.flags.safe_path}}) + "\\n")
''')


@pytest.fixture
def local(tmp_path):
    pkg = tmp_path / "pkg" / "credit"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "remote.py").write_text(FAKE_REMOTE)
    return LocalTransport(HostProfile(name="lap", transport="local", python=sys.executable,
                                      env={"PYTHONPATH": str(tmp_path / "pkg")}))


def test_parse_response_takes_last_sentinel():
    out = 'hello\n\x1eCREDIT\x1e{"ok": false}\n{"ok": true}\nbanner\x1eCREDIT\x1e{"ok": true, "result": 1}\n'
    assert parse_response(out) == {"ok": True, "result": 1}
    assert parse_response('{"ok": true}\n') is None


async def test_local_call_and_errors(local):
    rc = RemoteClient(local)
    res = await rc.call("hello", {"a": 1})
    assert res["verb"] == "hello" and res["req"] == {"a": 1} and res["flags"] is True  # python -P
    with pytest.raises(ServiceError) as e:
        await rc.call("fail")
    assert (e.value.code, e.value.fix) == ("not_found", "x")
    with pytest.raises(ServiceError) as e:
        await rc.call("crash")
    assert e.value.code == "internal" and "exited 3" in e.value.message
    with pytest.raises(ServiceError) as e:
        await rc.call("slow", timeout_s=0.5)
    assert e.value.code == "unreachable"
    assert (await local.status()).state == "local"


async def test_local_stream(local):
    s = await local.open_stream("follow")
    await s.send({"runs": {}})
    await s.send({"add": {"r": None}})
    assert (await s.readline())["echo"] == {"runs": {}}
    assert (await s.readline())["echo"] == {"add": {"r": None}}
    await s.close()
    assert s.returncode == 0


FAKE_SSH = textwrap.dedent('''\
    #!/bin/sh
    echo "$@" >> "$FAKE_SSH_LOG"
    case "$1" in
      -G) echo "hostname x"; echo "controlpath $FAKE_SSH_CP"; exit 0;;
      -O) echo "No ControlPath specified" >&2; exit 255;;
    esac
    case "$FAKE_SSH_MODE" in
      denied) echo "user@x: Permission denied (publickey,keyboard-interactive)." >&2; exit 255;;
      down) echo "ssh: connect to host x port 22: Network is unreachable" >&2; exit 255;;
      ok) cat > /dev/null; printf '\\036CREDIT\\036{"ok": true, "protocol": 1, "result": {"user": "u"}}\\n'; exit 0;;
    esac
''')


@pytest.fixture
def ssh(tmp_path, monkeypatch):
    bin_ = tmp_path / "ssh"
    bin_.write_text(FAKE_SSH)
    bin_.chmod(bin_.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_SSH_LOG", str(tmp_path / "ssh.log"))
    monkeypatch.setenv("FAKE_SSH_CP", "none")
    prof = HostProfile(name="casper", transport="ssh", ssh="casper", python="/glade/env with space/bin/python",
                       env={"CREDIT_HOME": "/tmp/x y"})
    return SSHTransport(prof, ssh_bin=str(bin_), control_dir=tmp_path / "cm"), tmp_path


async def test_ssh_argv_and_control_path(ssh, monkeypatch):
    t, tmp = ssh
    monkeypatch.setenv("FAKE_SSH_MODE", "ok")
    res = await RemoteClient(t).call("hello")
    assert res == {"user": "u"}
    argv = t.argv("sync")
    assert argv[:2] == [t.ssh_bin, "-T"]
    opts = " ".join(argv)
    assert "BatchMode=yes" in opts and "ControlMaster=no" in opts and "ControlMaster=auto" not in opts
    assert f"ControlPath={tmp / 'cm' / '%C'}" in opts
    assert stat.S_IMODE(os.stat(tmp / "cm").st_mode) == 0o700
    words = shlex.split(argv[-1])
    assert words == ["env", "CREDIT_HOME=/tmp/x y", "/glade/env with space/bin/python", "-P", "-m", "credit.remote", "sync"]
    login = t.login_command()
    assert "ControlMaster=yes" in login and login.endswith("-fN casper")


async def test_ssh_uses_users_control_path(ssh, monkeypatch):
    t, tmp = ssh
    monkeypatch.setenv("FAKE_SSH_CP", "/home/u/.ssh/cm-%r@%h:%p")
    await t.prepare()
    assert t.control_path == "/home/u/.ssh/cm-%r@%h:%p"


async def test_ssh_failures(ssh, monkeypatch):
    t, tmp = ssh
    monkeypatch.setenv("FAKE_SSH_MODE", "denied")
    with pytest.raises(ServiceError) as e:
        await RemoteClient(t).call("hello")
    assert e.value.code == "needs_login"
    assert e.value.data == {"host": "casper", "login_command": t.login_command()}
    st = await t.status()
    assert st.state == "needs_login" and st.login_command == t.login_command()
    monkeypatch.setenv("FAKE_SSH_MODE", "down")
    with pytest.raises(ServiceError) as e:
        await RemoteClient(t).call("hello")
    assert e.value.code == "unreachable" and "Network is unreachable" in e.value.message
    assert (await t.status()).state == "unreachable"
    with pytest.raises(TransportError):
        raise t.classify_failure(255, "Connection refused")


async def test_cancelled_stream_close_kills_and_reraises(local):
    import asyncio

    s = await local.open_stream("slow")  # reads stdin to EOF, then sleeps 5 s
    task = asyncio.create_task(s.close(timeout_s=30))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert s.returncode is not None  # the process group was killed
