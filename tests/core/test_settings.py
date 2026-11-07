import os
import stat

from credit_mcp.core.settings import HostProfile, credit_mcp_home, ensure_token, load_settings


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_ensure_token_fixes_permissions(tmp_path):
    home = tmp_path / "h"
    tok = ensure_token(home)
    assert len(tok) > 20 and mode(home) == 0o700 and mode(home / "token") == 0o600
    os.chmod(home, 0o755)
    os.chmod(home / "token", 0o644)
    assert ensure_token(home) == tok
    assert mode(home) == 0o700 and mode(home / "token") == 0o600


def test_home_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDIT_MCP_HOME", str(tmp_path / "env"))
    assert credit_mcp_home() == tmp_path / "env"
    assert credit_mcp_home(tmp_path / "x") == tmp_path / "x"


def test_load_and_save_roundtrip(tmp_path):
    s = load_settings(tmp_path)
    assert s.hosts == {} and s.option("plan_ttl_s") == 1800
    s.hosts["casper"] = HostProfile.from_dict("casper", {"ssh": "casper", "python": "/p/python", "env": {"A": 1}})
    s.default_host = "casper"
    s.save()
    t = load_settings(tmp_path)
    assert t.hosts["casper"].transport == "ssh" and t.hosts["casper"].env == {"A": "1"}
    assert t.resolve_default() == "casper"
