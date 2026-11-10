"""The GUI's generated types (credit-gui/src/api/types.gen.ts) must match the models: run scripts/gen_ts.py."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "gen_ts.py"


def test_gui_types_are_current() -> None:
    spec = importlib.util.spec_from_file_location("gen_ts", SCRIPT)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    if not gen.OUT.exists():
        pytest.skip(f"no credit-gui checkout next to credit-mcp ({gen.OUT})")
    assert gen.OUT.read_text() == gen.generate(), "types.gen.ts is out of date: run .venv/bin/python scripts/gen_ts.py"
