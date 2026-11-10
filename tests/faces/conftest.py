from dataclasses import dataclass

import pytest

from credit_mcp.faces import http_app


@pytest.fixture(autouse=True)
def no_built_gui(tmp_path, monkeypatch):
    """Tests see the placeholder page at `/` whether or not the GUI was built into static/gui/; the GUI tests pass
    their own `gui_dir`."""
    monkeypatch.setattr(http_app, "GUI_DIR", tmp_path / "no-gui")


@dataclass
class World:
    """What `world` put on the fake HPC: a running train run and a completed rollout run, plus an experiment folder."""

    train: str
    rollout: str
    exp: str  # an experiment directory under the HPC home (an allowed root), with an unadopted save_loc `old/`
    cfg: str  # its config.yml


@pytest.fixture
def world(hpc) -> World:
    exp = hpc.home / "exp"
    exp.mkdir()
    cfg = exp / "config.yml"
    cfg.write_text(f"# CREDIT gen2 starter\nsave_loc: {exp / 'wx'}\ntrainer:\n  type: gen2\n  epochs: 4\n"
                   "  num_epoch: 2\npbs:\n  conda: credit\n  walltime: '01:00:00'\n")
    (exp / "old").mkdir()  # an earlier run's save_loc, not in the ledger (adopt needs its config)
    (exp / "old" / "model.yml").write_text(f"save_loc: {exp / 'old'}\ntrainer:\n  epochs: 2\n  num_epoch: 2\n")
    train = hpc.create_run(name="wxformer_1deg_v3", jobs=2, epochs_total=4, epochs_per_job=2, save_loc=str(exp / "wx"))
    job = hpc.start_job(train, 1)
    hpc.train_epoch(train, 1, epoch=0, batches=2, train_loss=0.52, valid_loss=0.5)
    hpc.train_epoch(train, 1, epoch=1, batches=2, train_loss=0.46, valid_loss=0.48)
    hpc.append_log(train, job, "WARNING lr low\n")
    rollout = hpc.create_run(kind="rollout", name="wxformer_rollout", epochs_total=None, epochs_per_job=None)
    hpc.start_job(rollout, 1)
    hpc.finish_job(rollout, 1, 0)
    return World(train=train, rollout=rollout, exp=str(exp), cfg=str(cfg))
