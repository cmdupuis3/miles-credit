"""Integration tests: the real `credit.remote` (cmd/miles-credit) through LocalTransport and its local scheduler."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from credit_mcp.core.fake import miles_credit_checkout
from credit_mcp.core.service import Service
from credit_mcp.core.settings import HostProfile
from credit_mcp.core.transport import LocalTransport

REPO = miles_credit_checkout()  # ../miles-credit, or $CREDIT_MILES_CREDIT (the fake HPC uses the same one)
FAKE_TRAINER = Path(__file__).with_name("fake_trainer.py")


def _remote_importable() -> bool:
    if not (REPO / "credit" / "remote").exists() and not (REPO / "credit" / "remote.py").exists():
        return False
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    r = subprocess.run([sys.executable, "-P", "-c", "import credit.remote, credit.events"], env=env,
                       capture_output=True, timeout=60)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not _remote_importable(), reason="credit.remote (cmd/miles-credit) not importable yet")


@pytest.fixture
def hpc_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CREDIT_MCP_HOME", str(tmp_path / "mcp-home"))
    env = {
        "HOME": str(home),
        "CREDIT_HOME": str(home / ".credit"),
        # Without a remote.yaml nothing is served by default (DESIGN §10.4), so name the test HOME explicitly.
        "CREDIT_REMOTE_ALLOW": str(home),
        "PYTHONPATH": str(REPO),
        "CREDIT_REMOTE_LOCAL_CMD": f"{sys.executable} {FAKE_TRAINER}",
        "FAKE_EPOCHS": "3",
        "FAKE_BATCHES": "5",
        "FAKE_STEP_S": "0.05",
        "FAKE_FAIL": "",
        "FAKE_SLEEP": "0",
    }
    for var in ("SCRATCH", "WORK", "PSCRATCH", "CREDIT_REMOTE_ALLOW", "CREDIT_RUN_DIR"):
        monkeypatch.delenv(var, raising=False)
    return {"home": home, "env": env, "tmp": tmp_path}


def make_config(hpc_env, name="exp", epochs=3, num_epoch=3):
    exp = hpc_env["home"] / name
    exp.mkdir(exist_ok=True)
    cfg = exp / "config.yml"
    cfg.write_text(f"# experiment {name}\nsave_loc: {exp / 'save'}\ntrainer:\n  epochs: {epochs}  # total\n"
                   f"  num_epoch: {num_epoch}\n  train_batch_size: 2\n")
    return cfg


def make_service(hpc_env, **env_overrides) -> Service:
    env = {**hpc_env["env"], **env_overrides}
    t = LocalTransport(HostProfile(name="laptop", transport="local", python=sys.executable, env=env))
    svc = Service(home=hpc_env["tmp"] / "mcp", transports={"laptop": t}, auto_sync=False, owner=True)
    svc.follow_interval_s = 0.2
    svc.wait_sync_every_s = 0.5
    return svc
