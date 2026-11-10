"""credit-mcp subcommands that don't need HPC."""

import importlib
import sys

import pytest
import yaml

from credit_mcp.core.fake import FakeHPC, FakeTransport
from credit_mcp.core.service import Service
from credit_mcp.faces import cli


def fake_casper(monkeypatch, hpc: FakeHPC) -> None:
    """`make_service` builds the real Service with its `casper` host backed by the fake HPC."""
    monkeypatch.setattr(cli, "make_service", lambda home=None: Service(
        home=home, transports={"casper": FakeTransport("casper", hpc)}, clock=hpc.clock, auto_sync=False, owner=True))


def test_add_host_and_hosts(tmp_path, capsys) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main_mcp(["--home", str(tmp_path), "add-host", "casper", "--ssh", "u123@casper.hpc.ucar.edu",
                      "--python", "/glade/u/home/u/.conda/envs/credit/bin/python"])
    assert e.value.code == 0
    captured = capsys.readouterr()
    assert "click Connect" in captured.out and "warning" not in captured.err
    with pytest.raises(SystemExit):
        cli.main_mcp(["--home", str(tmp_path), "add-host", "laptop", "--local", "--python", "/usr/bin/python3",
                      "--env", "PYTHONPATH=/abs/miles-credit"])
    cfg = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert cfg["default_host"] == "casper"
    # CONTRACTS "Transports": new SSH hosts default to the studio's in-process session.
    assert cfg["hosts"]["casper"]["ssh"] == "u123@casper.hpc.ucar.edu" and cfg["hosts"]["casper"]["transport"] == "inproc"
    assert cfg["hosts"]["laptop"] == {"transport": "local", "python": "/usr/bin/python3",
                                      "env": {"PYTHONPATH": "/abs/miles-credit"}}
    capsys.readouterr()
    with pytest.raises(SystemExit) as e:
        cli.main_mcp(["--home", str(tmp_path), "hosts"])
    assert e.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("* casper") and "inproc u123@casper.hpc.ucar.edu" in lines[0]
    assert lines[1].startswith("  laptop") and "local" in lines[1]


def test_add_host_openssh_is_opt_in_with_warning(tmp_path, capsys) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main_mcp(["--home", str(tmp_path), "add-host", "derecho", "--ssh", "derecho", "--openssh",
                      "--python", "/p/python"])
    assert e.value.code == 0
    err = capsys.readouterr().err
    assert "warning" in err and "ControlMaster" in err and "any process running as you" in err
    cfg = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert cfg["hosts"]["derecho"]["transport"] == "ssh" and cfg["hosts"]["derecho"]["ssh"] == "derecho"
    # An alias without user@ under inproc gets a note: the in-process session doesn't read ~/.ssh/config.
    with pytest.raises(SystemExit):
        cli.main_mcp(["--home", str(tmp_path), "add-host", "casper", "--ssh", "casper", "--python", "/p/python"])
    assert "~/.ssh/config" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        cli.main_mcp(["--home", str(tmp_path), "add-host", "x", "--local", "--openssh", "--python", "/p"])
    assert e.value.code == 2


def test_existing_ssh_profiles_keep_working(tmp_path) -> None:
    from credit_mcp.core.settings import load_settings
    from credit_mcp.core.transport import SSHTransport, make_transport

    (tmp_path / "config.yaml").write_text("hosts:\n  casper: {ssh: casper, python: /p}\n"
                                          "  derecho: {transport: ssh, ssh: derecho, python: /p}\n")
    s = load_settings(tmp_path)
    assert {h.transport for h in s.hosts.values()} == {"ssh"}
    assert all(isinstance(make_transport(h), SSHTransport) for h in s.hosts.values())


def test_doctor_recommends_inproc_for_ssh_profiles(tmp_path, capsys, monkeypatch, hpc) -> None:
    (tmp_path / "config.yaml").write_text("hosts:\n  casper: {transport: ssh, ssh: casper, python: /p}\n")
    fake_casper(monkeypatch, hpc)
    with pytest.raises(SystemExit) as e:
        cli.main_mcp(["--home", str(tmp_path), "doctor"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("casper       connected")
    assert "tip: casper uses OpenSSH" in out and "credit-mcp add-host casper --ssh USER@HOSTNAME" in out


def test_add_host_needs_ssh_or_local(tmp_path) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main_mcp(["--home", str(tmp_path), "add-host", "x", "--python", "/p"])
    assert e.value.code == 2


def test_doctor_uses_service(tmp_path, capsys, monkeypatch, hpc) -> None:
    hpc.needs_login = True
    fake_casper(monkeypatch, hpc)
    with pytest.raises(SystemExit) as e:
        cli.main_mcp(["--home", str(tmp_path), "doctor"])
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "casper" in out and "needs_login" in out and "log in with: ssh -o ControlMaster=yes" in out


def test_missing_core_service_gives_clear_error(monkeypatch, capsys) -> None:
    monkeypatch.setitem(sys.modules, "credit_mcp.core.service", None)  # makes the import fail
    with pytest.raises(SystemExit) as e:
        cli.make_service()
    assert e.value.code == 2
    assert "core service is not available" in capsys.readouterr().err


def test_entry_points_importable() -> None:
    mod = importlib.import_module("credit_mcp.faces.cli")
    assert callable(mod.main_mcp) and callable(mod.main_studio)


@pytest.mark.anyio
async def test_stdio_server_end_to_end(tmp_path) -> None:
    """`credit-mcp` (stdio) with the real CLI path and Service, its host backed by core's fake HPC."""
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    script = (
        "from credit_mcp.core.fake import FakeHPC, FakeTransport\n"
        "from credit_mcp.core.service import Service\n"
        "from credit_mcp.faces import cli\n"
        f"hpc = FakeHPC({str(tmp_path / 'hpc')!r})\n"
        "hpc.create_run(); hpc.create_run(kind='rollout')\n"
        f"cli.make_service = lambda home=None: Service(home={str(tmp_path / 'home')!r}, auto_sync=False, owner=True,\n"
        "    transports={'fake': FakeTransport('fake', hpc)}, clock=hpc.clock)\n"
        "cli.main_mcp(['serve', '--no-sandbox'])\n"  # the re-exec would drop the fake
    )
    params = StdioServerParameters(command=sys.executable, args=["-c", script], cwd=str(tmp_path))
    async with Client(params) as c:
        r = await c.call_tool("list_runs", {})
        assert not r.is_error and "2 runs" in r.content[0].text


def test_studio_refuses_non_loopback_bind(capsys) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main_studio(["--host", "0.0.0.0"])
    assert e.value.code == 2
    assert "--allow-remote" in capsys.readouterr().err
