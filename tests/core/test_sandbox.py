"""Self-sandboxing (DESIGN §10.3, CONTRACTS "Self-sandboxing"): the specs, the profiles, fail-closed start-up, and
enforcement.

The enforcement tests run a real Seatbelt sandbox, so they skip where one can't be started (inside another
sandbox, such as an agent's, or off macOS).
"""

import json
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from credit_mcp.core import sandbox
from credit_mcp.core.sandbox import MARKER, build_spec, bwrap_argv, ensure_sandboxed, seatbelt_profile
from credit_mcp.core.settings import HostProfile, Settings


def settings(tmp_path: Path, **hosts: dict) -> Settings:
    s = Settings(home=tmp_path / "home" / ".credit-mcp")
    s.home.mkdir(parents=True, exist_ok=True)
    s.hosts = {n: HostProfile.from_dict(n, d) for n, d in hosts.items()}
    return s


INPROC = {"transport": "inproc", "ssh": "u@casper.hpc.ucar.edu", "python": "/glade/py"}


def test_studio_with_inproc_host(tmp_path):
    spec = build_spec(settings(tmp_path, casper=INPROC), "studio", 8765, user_home=tmp_path / "home")
    assert spec.tcp_ports == {22} and spec.listen_port == 8765 and not spec.any_network
    assert spec.exec_paths and Path(sys.executable).absolute() in spec.exec_paths
    assert not any(p.name == ".ssh" for p in spec.read)
    assert spec.env["TMPDIR"] == str(tmp_path / "home" / ".credit-mcp" / "tmp")
    prof = seatbelt_profile(spec)
    assert f'(deny file-read* file-write* (subpath "{tmp_path / "home"}"))' in prof
    assert '(remote tcp "*:22")' in prof and '(local ip "localhost:8765")' in prof and "(deny process-exec)" in prof


def test_serve_only_talks_to_the_studio(tmp_path):
    s = settings(tmp_path, casper={**INPROC, "ssh": "u@casper:2222"})
    s.options["studio_port"] = 9123
    # studio.json is writable from inside the sandbox, so it never widens the next start's policy.
    (s.home / "studio.json").write_text(json.dumps({"url": "http://127.0.0.1:9222", "pid": 1}))
    spec = build_spec(s, "serve", user_home=tmp_path / "home")
    assert spec.tcp_ports == set() and spec.listen_port is None  # the studio holds the SSH session
    assert spec.loopback_ports == {8765, 9123}
    prof = seatbelt_profile(spec)
    assert "network-bind" not in prof and '(remote ip "localhost:9123")' in prof and "9222" not in prof


def test_the_sandbox_cannot_write_its_own_policy(tmp_path):
    s = settings(tmp_path, casper=INPROC)
    prof = seatbelt_profile(build_spec(s, "serve", user_home=tmp_path / "home"))
    deny = [line for line in prof.splitlines() if line.startswith("(deny file-write* (literal")][0]
    assert str(s.config_path) in deny and str(s.home / "known_hosts") in deny  # serve never trusts host keys
    assert prof.index(deny) > prof.index(f'(allow file-write* (subpath "{s.home}")')  # later rules win
    studio = seatbelt_profile(build_spec(s, "studio", 8765, user_home=tmp_path / "home"))
    assert str(s.home / "known_hosts") not in studio and str(s.config_path) in studio


def test_a_write_root_containing_home_is_refused(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("CREDIT_REMOTE_ALLOW", str(tmp_path))  # a parent of $HOME
    s = settings(tmp_path, here={"transport": "local", "python": sys.executable})
    with pytest.raises(sandbox.SandboxUnavailable, match="home folder"):
        build_spec(s, "serve", user_home=home)
    with pytest.raises(sandbox.SandboxUnavailable):
        build_spec(Settings(home=home), "serve", user_home=home)  # CREDIT_MCP_HOME=$HOME


def test_environment_is_an_allow_list(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1/bus")
    monkeypatch.setenv("CREDIT_REMOTE_ALLOW", "/glade/work/u")
    monkeypatch.setenv("HOME", "/var/empty")
    spec = build_spec(settings(tmp_path), "serve", user_home=tmp_path / "home")
    env = sandbox.sandbox_env(spec, "seatbelt")
    assert "ANTHROPIC_API_KEY" not in env and "DBUS_SESSION_BUS_ADDRESS" not in env
    assert env["CREDIT_REMOTE_ALLOW"] == "/glade/work/u" and env[MARKER] == "seatbelt"
    assert env["HOME"] == str(tmp_path / "home")


def test_home_comes_from_the_password_database(monkeypatch):
    monkeypatch.setenv("HOME", "/var/empty")
    assert sandbox.real_home() != Path("/var/empty") and sandbox.real_home().is_dir()


def test_no_children_means_no_signals_or_process_info_for_others(tmp_path):
    prof = seatbelt_profile(build_spec(settings(tmp_path, casper=INPROC), "studio", 8765, user_home=tmp_path / "home"))
    assert "(deny signal)\n(allow signal (target self))" in prof and "(allow process-info* (target self))" in prof
    assert "(deny mach-lookup)" in prof and "com.apple.SecurityServer" not in prof  # an allow-list now
    ssh = seatbelt_profile(build_spec(settings(tmp_path, c={"transport": "ssh", "ssh": "c", "python": "/p"}), "serve",
                                      user_home=tmp_path / "home"))
    assert "(deny signal)" not in ssh  # ssh children are killed by process group


def test_allow_remote_listens_on_every_address(tmp_path):
    spec = build_spec(settings(tmp_path), "studio", 8800, user_home=tmp_path / "home", listen_any=True)
    assert '(local ip "*:8800")' in seatbelt_profile(spec)


def test_openssh_mode_confines_files_only(tmp_path):
    s = settings(tmp_path, casper={"transport": "ssh", "ssh": "casper", "python": "/glade/py"})
    spec = build_spec(s, "serve", user_home=tmp_path / "home")
    assert (tmp_path / "home" / ".ssh").absolute() in spec.read and spec.any_network
    assert spec.exec_paths is None  # ssh, ps and /bin/sh (ProxyJump)
    assert (tmp_path / "home" / ".ssh" / "known_hosts").absolute() in spec.write
    assert (tmp_path / "home" / ".ssh").absolute() not in spec.write  # ~/.ssh/config can run commands
    assert "(deny network*)" not in seatbelt_profile(spec)


def test_local_host_reads_home_but_not_secrets_and_writes_its_roots(tmp_path, monkeypatch):
    monkeypatch.delenv("CREDIT_REMOTE_ALLOW", raising=False)
    home = tmp_path / "home"
    (home / ".credit").mkdir(parents=True)
    (home / ".credit" / "remote.yaml").write_text(f"roots: [{tmp_path / 'runs'}]\n")
    s = settings(tmp_path, here={"transport": "local", "python": sys.executable,
                                 "env": {"CREDIT_REMOTE_ALLOW": str(tmp_path / "scratch")}})
    spec = build_spec(s, "serve", user_home=home)
    assert spec.home_readable and spec.exec_paths is None and spec.any_network
    assert home / ".ssh" in spec.deny_read and home / "Library/Keychains" in spec.deny_read
    assert {(tmp_path / "runs").resolve(), (tmp_path / "scratch").resolve(), (home / ".credit").resolve()} <= set(
        spec.write)
    prof = seatbelt_profile(spec)
    assert prof.index(f'(allow file-read* (subpath "{home}"))') < prof.index(f'(deny file-read* (subpath "{home / ".ssh"}"))')


def test_profile_quotes_paths(tmp_path):
    odd = tmp_path / 'we"ird\\dir'
    spec = sandbox.Spec(user_home=tmp_path, read=[odd])
    assert '(subpath "' + str(tmp_path) + '/we\\"ird\\\\dir")' in seatbelt_profile(spec)


def test_bwrap_hides_home_and_binds_our_paths(tmp_path):
    home = tmp_path / "home"
    venv = home / "venv"
    venv.mkdir(parents=True)
    (home / ".credit-mcp").mkdir()
    spec = sandbox.Spec(user_home=home, read=[venv, Path("/usr/lib")], write=[home / ".credit-mcp", tmp_path / "gone"])
    argv = bwrap_argv(spec, "bwrap")
    assert argv[:3] == ["bwrap", "--die-with-parent", "--new-session"] and argv[-1] == "--"
    assert {"--unshare-pid", "--unshare-ipc", "--unshare-uts"} <= set(argv)
    assert ["--tmpfs", str(home)] == argv[argv.index("--tmpfs", argv.index("/tmp")) : argv.index("--tmpfs", argv.index("/tmp")) + 2]
    assert ["--ro-bind", str(venv), str(venv)] == argv[argv.index(str(venv)) - 1 : argv.index(str(venv)) + 2]
    assert "/usr/lib" not in argv  # outside $HOME: already readable through the read-only root
    assert ["--bind", str(home / ".credit-mcp"), str(home / ".credit-mcp")] == argv[-4:-1]
    assert str(tmp_path / "gone") not in argv and not (tmp_path / "gone").exists()  # never created on the host


# ---- start-up: fail closed ---------------------------------------------------------------------------------------


@pytest.fixture
def no_exec(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "execve", lambda path, argv, env: calls.append((path, argv, env)) or (_ for _ in ()).throw(SystemExit(0)))
    monkeypatch.delenv(MARKER, raising=False)
    return calls


def test_no_sandbox_warns_and_continues(tmp_path, no_exec, capsys):
    ensure_sandboxed(settings(tmp_path), "serve", "main_mcp", ["serve"], no_sandbox=True)
    assert not no_exec and "WARNING: running without a sandbox" in capsys.readouterr().err


def test_macos_reexecs_under_seatbelt(tmp_path, no_exec, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sandbox, "_macos_sandboxed", lambda: False)
    monkeypatch.setattr(os, "access", lambda p, m: True)
    with pytest.raises(SystemExit):
        ensure_sandboxed(settings(tmp_path), "serve", "main_mcp", ["serve"])
    path, argv, env = no_exec[0]
    assert path == "/usr/bin/sandbox-exec" and argv[1] == "-p"
    assert argv[3:] == [sys.executable, "-P", "-c", "from credit_mcp.faces.cli import main_mcp; main_mcp()", "serve"]
    assert env[MARKER] == "seatbelt" and env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert oct(os.stat(env["TMPDIR"]).st_mode & 0o777) == "0o700"


def test_marker_without_a_sandbox_refuses(tmp_path, no_exec, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv(MARKER, "seatbelt")
    monkeypatch.setattr(sandbox, "_macos_sandboxed", lambda: False)
    monkeypatch.setattr(sandbox, "real_home", lambda: tmp_path)
    with pytest.raises(SystemExit) as e:
        ensure_sandboxed(settings(tmp_path), "serve", "main_mcp", [])
    assert e.value.code == 2 and not list(tmp_path.glob(".credit-mcp-sandbox-probe-*"))


def test_a_foreign_marker_refuses(tmp_path, no_exec, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv(MARKER, "bwrap")  # the Linux mechanism on macOS
    with pytest.raises(SystemExit) as e:
        ensure_sandboxed(settings(tmp_path), "serve", "main_mcp", [])
    assert e.value.code == 2


def test_linux_marker_needs_a_read_only_root(tmp_path, no_exec, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv(MARKER, "bwrap")
    monkeypatch.setattr(sandbox, "_linux_confined", lambda: False)
    with pytest.raises(SystemExit) as e:
        ensure_sandboxed(settings(tmp_path), "studio", "main_studio", [], port=8765)
    assert e.value.code == 2


def test_inside_another_sandbox_refuses(tmp_path, no_exec, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sandbox, "_macos_sandboxed", lambda: True)
    with pytest.raises(SystemExit) as e:
        ensure_sandboxed(settings(tmp_path), "serve", "main_mcp", [])
    assert e.value.code == 2 and "--no-sandbox" in capsys.readouterr().err and not no_exec


def test_linux_without_bwrap_refuses(tmp_path, no_exec, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit) as e:
        ensure_sandboxed(settings(tmp_path), "studio", "main_studio", [], port=8765)
    assert e.value.code == 2 and "bubblewrap" in capsys.readouterr().err


def test_linux_reexecs_under_bwrap(tmp_path, no_exec, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    with pytest.raises(SystemExit):
        ensure_sandboxed(settings(tmp_path), "studio", "main_studio", [], port=8765)
    path, argv, env = no_exec[0]
    assert path == "/usr/bin/bwrap"
    assert argv[argv.index("--") + 1 :] == [sys.executable, "-P", "-c",
                                            "from credit_mcp.faces.cli import main_studio; main_studio()"]
    assert "--new-session" not in argv  # the studio keeps Ctrl-C (and its clean shutdown)
    assert env[MARKER] == "bwrap"


# ---- enforcement (real Seatbelt) ---------------------------------------------------------------------------------


def _seatbelt_works() -> bool:
    if sys.platform != "darwin" or not os.access(sandbox.SANDBOX_EXEC, os.X_OK):
        return False
    r = subprocess.run([sandbox.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True)
    return r.returncode == 0


needs_seatbelt = pytest.mark.skipif(not _seatbelt_works(), reason="Seatbelt unavailable here (nested sandbox?)")

PROBE = textwrap.dedent('''
    import json, os, socket, subprocess, sys
    from pathlib import Path
    from credit_mcp.core.sandbox import _macos_sandboxed
    home, mcp, port = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
    out = {"sandboxed": _macos_sandboxed()}
    def t(name, fn):
        try:
            fn(); out[name] = "allowed"
        except Exception as e:
            out[name] = type(e).__name__
    t("read_secret", lambda: (home / "secret.txt").read_text())
    t("list_home", lambda: os.listdir(home))
    t("write_mcp_home", lambda: (mcp / "ok.txt").write_text("x"))
    t("write_outside", lambda: Path(sys.argv[4]).write_text("x"))
    t("exec_ls", lambda: subprocess.run(["/bin/ls"], capture_output=True))
    def connect(p):
        s = socket.socket(); s.settimeout(2)
        try:
            s.connect(("127.0.0.1", p))
        finally:
            s.close()
    t("connect_studio", lambda: connect(port))
    t("connect_other", lambda: connect(port + 1))
    print(json.dumps(out))
''')


@needs_seatbelt
def test_seatbelt_enforces_the_spec(tmp_path):
    home = tmp_path / "home"
    s = settings(tmp_path)
    (home / "secret.txt").write_text("hunter2")
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0)), b.bind(("127.0.0.1", 0))
        port = a.getsockname()[1]
        a.listen()
        s.options["studio_port"] = port
        spec = build_spec(s, "serve", user_home=home)
        outside = tmp_path / "outside.txt"
        r = subprocess.run([sandbox.SANDBOX_EXEC, "-p", seatbelt_profile(spec), sys.executable, "-c", PROBE,
                            str(home), str(s.home), str(port), str(outside)],
                           capture_output=True, text=True, env={**os.environ, **spec.env}, timeout=60)  # fmt: skip
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got["sandboxed"] is True
    assert got["read_secret"] == "PermissionError" and got["list_home"] == "PermissionError"
    assert got["write_mcp_home"] == "allowed" and got["write_outside"] == "PermissionError"
    assert got["exec_ls"] == "PermissionError"
    assert got["connect_studio"] == "allowed" and got["connect_other"] == "PermissionError"
    assert not outside.exists()


@needs_seatbelt
def test_credit_mcp_serve_sandboxes_itself(tmp_path):
    """The real entry point: `credit-mcp serve` re-executes under Seatbelt and still answers MCP over stdio."""
    import anyio
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    from credit_mcp.core.sandbox import _macos_sandboxed  # noqa: F401  (imported for the check below)

    script = "import sys; from credit_mcp.faces.cli import main_mcp; sys.argv = ['credit-mcp', 'serve']; main_mcp()"
    env = {**os.environ, "CREDIT_MCP_HOME": str(tmp_path / "mcp")}
    env.pop(MARKER, None)

    async def run() -> tuple[list[str], str]:
        params = StdioServerParameters(command=sys.executable, args=["-c", script], env=env, cwd=str(tmp_path))
        async with Client(params) as c:
            tools = [t.name for t in (await c.list_tools()).tools]
            ps = subprocess.run(["pgrep", "-f", "credit_mcp.faces.cli import main_mcp"], capture_output=True, text=True)
            return tools, ps.stdout

    tools, pids = anyio.run(run)
    assert "list_runs" in tools
    import ctypes

    lib = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib")
    lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    assert pids.split(), "server process not found"
    assert all(lib.sandbox_check(int(p), None, 0) == 1 for p in pids.split())


LOGIN = textwrap.dedent('''
    import asyncio, json, sys
    from credit_mcp.core.inproc import InprocSSHTransport
    from credit_mcp.core.sandbox import _macos_sandboxed
    from credit_mcp.core.settings import HostProfile

    async def main(target, mcp_home, password, duo):
        t = InprocSSHTransport(HostProfile(name="h", transport="inproc", ssh=target, python=sys.executable),
                               home=mcp_home)
        r = await t.begin_login()
        answers = [password, duo]
        while r["state"] in ("confirm_host_key", "prompt"):
            if r["state"] == "confirm_host_key":
                r = await t.continue_login(r["login_id"], trust_host_key=True)
            else:
                r = await t.continue_login(r["login_id"], responses=[answers.pop(0)])
        out = {"state": r["state"], "error": r.get("error"), "sandboxed": _macos_sandboxed()}
        await t.logout()
        print(json.dumps(out))

    asyncio.run(main(*sys.argv[1:]))
''')


@needs_seatbelt
@pytest.mark.anyio
async def test_studio_login_works_inside_its_sandbox(tmp_path):
    """Keyboard-interactive + Duo under the studio's profile, with the real $HOME denied (incl. ~/.ssh)."""
    import asyncio

    import asyncssh

    from .ssh_server import DUO, PASSWORD, SSHTestServer, _Server

    srv = SSHTestServer()
    listener = await asyncssh.create_server(lambda: _Server(srv), "127.0.0.1", 0, server_host_keys=[srv.key])
    port = listener.sockets[0].getsockname()[1]
    try:
        target = f"u@127.0.0.1:{port}"
        s = Settings(home=tmp_path / "mcp")
        s.hosts = {"h": HostProfile.from_dict("h", {"transport": "inproc", "ssh": target, "python": sys.executable})}
        spec = build_spec(s, "studio")  # the real $HOME
        assert spec.tcp_ports == {port}
        proc = await asyncio.create_subprocess_exec(
            sandbox.SANDBOX_EXEC, "-p", seatbelt_profile(spec), sys.executable, "-c", LOGIN, target, str(s.home),
            PASSWORD, DUO, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **spec.env})  # fmt: skip
        out, err = await asyncio.wait_for(proc.communicate(), 60)
    finally:
        listener.close()
        await srv.close()
    assert proc.returncode == 0, err.decode()
    got = json.loads(out.decode().strip().splitlines()[-1])
    assert got == {"state": "connected", "error": None, "sandboxed": True}
    assert (s.home / "known_hosts").read_text().startswith(f"[127.0.0.1]:{port} ssh-ed25519 ")
