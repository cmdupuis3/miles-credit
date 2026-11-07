import pytest

from credit_mcp.faces import http_app

from .fakes import FakeService


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake() -> FakeService:
    return FakeService()


@pytest.fixture(autouse=True)
def no_built_gui(tmp_path, monkeypatch):
    """Tests see the placeholder page at `/` whether or not the GUI was built into static/gui/; the GUI tests pass
    their own `gui_dir`."""
    monkeypatch.setattr(http_app, "GUI_DIR", tmp_path / "no-gui")
