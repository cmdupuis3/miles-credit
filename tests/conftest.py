"""Shared fixtures: the real `Service` over core's in-process fake HPC (`credit_mcp.core.fake`)."""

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


def make_service(tmp_path, hpc: FakeHPC) -> Service:
    """A `Service` with one host, `fake`, backed by `hpc`; not started (the studio app's lifespan can start it)."""
    s = Service(home=tmp_path / "home", transports={"fake": FakeTransport("fake", hpc)}, clock=hpc.clock,
                auto_sync=False, owner=True)
    s.follow_interval_s = 0.05
    return s


@pytest.fixture
async def svc(tmp_path, hpc):
    s = make_service(tmp_path, hpc)
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


async def say_yes(context, params):
    """An MCP client whose user accepts every in-chat confirmation form."""
    from mcp_types import ElicitResult

    return ElicitResult(action="accept", content={"confirm": True})


async def say_no(context, params):
    from mcp_types import ElicitResult

    return ElicitResult(action="accept", content={"confirm": False})
