from __future__ import annotations

import pytest

from credit_mcp.core.fake import FakeHPC, FakeTransport
from credit_mcp.core.service import Service


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDIT_MCP_HOME", str(tmp_path / "mcp-home"))


@pytest.fixture
def hpc(tmp_path) -> FakeHPC:
    return FakeHPC(tmp_path / "hpc")


@pytest.fixture
async def svc(tmp_path, hpc):
    s = Service(home=tmp_path / "home", transports={"fake": FakeTransport("fake", hpc)}, clock=hpc.clock,
                auto_sync=False, owner=True)
    s.follow_interval_s = 0.05
    await s.start()
    try:
        yield s
    finally:
        await s.stop()
