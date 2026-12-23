"""A CREDIT Studio backed by a scripted fake HPC, for working on the GUI without a queue (DESIGN §9, gap 8).

It runs the real studio app (`credit_mcp.faces.http_app.create_app`) and the real `Service`, with core's `FakeHPC`
standing in for `python -m credit.remote` on a login node. The scenarios follow the sketch:

- wxformer_1deg_v3      training, job 4 of 10, epochs advancing live (progress, per-variable values, tqdm, CSV)
- crossformer_025deg_ft queued, job 1 of 8 waiting with an estimated start, jobs 2-8 held (afterok)
- hrrr_conus_unet       stopped: job 2 of 6 hit walltime during epoch 20; Claude has asked to resume it
- fuxi_6h_baseline      training completed, then a rollout wrote 30 of 30 forecasts; a second rollout is running
                        now, one more init every 20-40 s (rollout.progress)
- era5_crossformer_dbg  failed: CUDA out of memory in epoch 0

and two hosts: `casper` (connected) and `derecho`, an in-process host that needs Connect: confirm the host key, then
any password and any Duo answer. One more experiment appears there once you're in. Once its key is trusted, the
logged-out page can log a browser in with derecho too (any password and Duo).

    ../credit-mcp/.venv/bin/python dev/fake_studio.py               # http://localhost:8766, prints a login link
    ../credit-mcp/.venv/bin/python dev/fake_studio.py --offline     # same data, casper unreachable: stale states

Type `offline`, `online`, `link`, `show [note]` (Claude's show_in_studio), `guide` (a demo guide_user) or `quit`
in its terminal while it runs. State lives in --root (default
.fake-studio/), and is rebuilt on each start except with --offline.

Nothing here talks to a real host; the studio's home is inside --root, so your ~/.credit-mcp is untouched.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import random
import secrets
import shutil
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from credit_mcp.core.fake import FakeHPC, FakeTransport, miles_credit
from credit_mcp.core.inproc import InprocTransport
from credit_mcp.core.service import Service
from credit_mcp.core.settings import HostProfile, ensure_token
from credit_mcp.core.timeutil import parse_ts
from credit_mcp.core.transport import TransportError
from credit_mcp.models import ConnectionStatus, GuideStepIn
from credit_mcp.service_api import ServiceError
from credit_mcp.faces.http_app import create_app, link_url
from credit_mcp.faces.mcp_server import _tool_activity

HERE = Path(__file__).resolve().parent

VARS = [  # (column suffix, display unit, final RMSE, scale)
    ("prognostic/3d/temperature", "K", 0.47, 2.6),
    ("prognostic/3d/u_component_of_wind", "m/s", 1.60, 5.8),
    ("prognostic/3d/v_component_of_wind", "m/s", 1.55, 5.6),
    ("prognostic/3d/specific_humidity", "g/kg", 0.41, 1.4),
    ("prognostic/3d/geopotential", "m2/s2", 24.4, 190.0),
    ("prognostic/2d/2m_temperature", "K", 0.59, 3.1),
    ("prognostic/2d/surface_pressure", "Pa", 61.1, 410.0),
    ("diagnostic/2d/total_precipitation", "mm", 0.21, 0.6),
]


class LiveClock:
    """Wall-clock time plus an offset, so history can be written in the past and the live part in real time.

    `FakeHPC.train_epoch`-style helpers call `advance`; here that moves the offset forward."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, seconds: float) -> datetime:
        self.offset += timedelta(seconds=seconds)
        return self()

    def rewind(self, seconds: float) -> None:
        self.offset -= timedelta(seconds=seconds)


def demo_hpc(root: Path, clock: LiveClock, hostname: str) -> FakeHPC:
    """Core's FakeHPC (the real credit.remote verbs) dressed as an NCAR login node: its runs target casper, and
    examples/docs come from the miles-credit checkout. Budgets are set in `remote.yaml` once the history is built
    (see `main`), so the real `submit` enforces them."""
    hpc = FakeHPC(root, clock=clock, hostname=hostname)  # type: ignore[arg-type]
    hpc.credit_version = "2.1.0 (fake)"
    hpc.repo_root = Path(miles_credit().remote._repo_root())
    hpc.target_defaults.update(cluster="casper", server="casper-pbs", queue="casper", account="NVST0001")
    hpc.verbs["check"] = lambda req: demo_check(hpc, req)
    hpc.latency_s["check"] = 2.0  # like the real one's torch import
    return hpc


BUDGETS = {"budgets": {"max_gpu_hours_per_plan": 50.0, "max_gpu_hours_per_day": 1000.0}, "used_gpu_hours_24h": 12.4}


def demo_check(hpc: FakeHPC, req: dict[str, Any]) -> dict[str, Any]:
    """A few of `credit check`'s rules, with its finding shape (core fakes `check`: it needs torch)."""
    text = req.get("yaml")
    if text is None and req.get("config"):
        text = Path(miles_credit().runs.resolve_in_scope(req["config"])).read_text()
    findings: list[dict[str, Any]] = []

    def add(severity: str, where: str, message: str, fix: str | None = None) -> None:
        findings.append({"severity": severity, "where": where, "message": message, "fix": fix})

    try:
        conf = yaml.safe_load(text or "") or {}
    except yaml.YAMLError as e:
        add("error", "config", f"YAML failed to parse: {e}")
        conf = {}
    tr = conf.get("trainer") or {}
    pbs = conf.get("pbs") or {}
    par = (tr.get("parallelism") or {}).get("data")
    if par is not None and par not in ("none", "ddp", "fsdp2"):
        add("error", "trainer.parallelism.data", f"'{par}' is not a data parallelism.", "Use one of: none, ddp, fsdp2")
    epochs, per_job = tr.get("epochs"), tr.get("num_epoch")
    if isinstance(epochs, int) and isinstance(per_job, int) and per_job > epochs:
        add("error", "trainer.num_epoch", f"num_epoch ({per_job}) is more than epochs ({epochs}).",
            f"trainer.num_epoch: {epochs}")
    wall_raw = pbs.get("walltime")
    wall = str(wall_raw or "")
    hours = None
    if isinstance(wall_raw, int):  # PyYAML reads 12:00:00 as base-60 seconds
        hours, wall = wall_raw / 3600, f"{wall_raw // 3600:02d}:{wall_raw % 3600 // 60:02d}:00"
    elif wall.count(":") == 2:
        hours = int(wall.split(":")[0]) + int(wall.split(":")[1]) / 60
    if isinstance(per_job, int) and hours is not None:
        if per_job * 1.15 > hours:
            add("warning", "trainer.num_epoch", f"{per_job} epochs at about 1 h 9 min each won't fit in "
                f"walltime {wall}: the job would be killed mid-epoch.",
                f"trainer.num_epoch: {max(1, int(hours / 1.15))}")
    if not tr.get("save_metric_vars"):
        add("info", "trainer.save_metric_vars", "Per-variable metrics won't be written to training_log.csv.")
    if (conf.get("data") or {}).get("forecast_len") == 0:
        add("error", "data.forecast_len", "forecast_len 0 is a gen1 value; gen2 is 1-indexed.",
            "data.forecast_len: 1")
    return {"report": {"config": req.get("config"), "errors": sum(f["severity"] == "error" for f in findings),
                       "warnings": sum(f["severity"] == "warning" for f in findings), "findings": findings},
            "derived": {"n_jobs": -(-int(epochs) // int(per_job)) if isinstance(epochs, int) and
                        isinstance(per_job, int) and per_job else None}}


def config_yaml(save_loc: Path, name: str, model: str, epochs: int, num_epoch: int, walltime: str,
                cluster: str = "casper") -> str:
    return f"""# CREDIT gen2 config for {name}
save_loc: {save_loc}
seed: 1000

data:
  source:
    ERA5:
      level_coord: level
      levels: [10, 50, 100, 200, 300, 500, 700, 850, 925, 1000]
      variables:
        prognostic:
          vars_3D: [temperature, u_component_of_wind, v_component_of_wind, specific_humidity, geopotential]
          vars_2D: [2m_temperature, surface_pressure]
          path: /glade/campaign/cisl/aiml/credit/era5_1deg/all_in_one/ERA5_1deg_6h*
        diagnostic:
          vars_2D: [total_precipitation]
          path: /glade/campaign/cisl/aiml/credit/era5_1deg/all_in_one/ERA5_1deg_6h*
  start_datetime: "1979-01-01"
  end_datetime: "2017-12-31"
  timestep: 6h
  history_len: 1
  forecast_len: 1   # gen2 is 1-indexed

validation_data:
  start_datetime: "2018-01-01"
  end_datetime: "2019-12-31"
  forecast_len: 1

preblocks:
  per_step:
    scaler:
      type: bridgescaler_transform
      args: {{scaler_path: {save_loc}/standard_scaler.json, data_type: train}}
    concat: {{type: concat}}

model:
  type: {model}  # see `credit components models`
  frames: 1
  image_height: 192
  image_width: 288
  dim: [64, 128, 256, 512]
  depth: [2, 2, 8, 2]
  dropout: 0.0

loss:
  training_loss: mse
  use_latitude_weighting: true
  use_variable_weights: true

trainer:
  type: era5-gen2
  parallelism: {{data: fsdp2, tensor: 1, domain: 1}}
  epochs: &epochs {epochs}   # total, across chained jobs
  num_epoch: {num_epoch}         # per job
  batches_per_epoch: 1000
  valid_batches_per_epoch: 50
  learning_rate: 1.0e-03
  weight_decay: 0.0
  train_batch_size: 1
  valid_batch_size: 1
  use_scheduler: true
  scheduler:
    scheduler_type: linear-warmup-cosine
    warmup_steps: 1000
    total_epochs: *epochs
    min_lr: 1.0e-05
  amp: false
  activation_checkpoint: true
  grad_max_norm: 1.0
  thread_workers: 4
  save_metric_vars: true
  load_weights: false
  reload_epoch: false

inference:
  run_mode: batch
  save_forecast: {save_loc}/forecasts

pbs:
  conda: credit-derecho
  project: NAML0001
  job_name: {name}
  walltime: {walltime}
  nodes: 1
  ncpus: 64
  ngpus: 4
  mem: 480GB
  queue: {"casper" if cluster == "casper" else "main"}
"""


class FakeLoginSession(FakeTransport):
    """Stands in for the studio's in-process SSH session (CONTRACTS "Logging in to an inproc host"): a host key to
    confirm on first contact, then a password prompt and a Duo prompt. Any answer works; nothing is kept."""

    kind = "inproc"

    def __init__(self, name: str, hpc: FakeHPC):
        super().__init__(name, hpc)
        self.profile = HostProfile(name=name, transport="inproc", ssh=f"you@{name}.fake", python="/fake/python")
        self.connected = False
        self.trusted = False
        self.logins: dict[str, str] = {}
        self.fresh: set[str] = set()  # login ids that log a browser in to the studio
        self.since = 0.0

    def login_hint(self) -> str:
        return f"Open CREDIT Studio and click Connect next to {self.host}"

    def _gate(self) -> None:
        if not self.connected:
            raise TransportError("needs_login", f"No session to {self.host}: Connect in CREDIT Studio", returncode=255)
        super()._gate()

    async def status(self) -> ConnectionStatus:
        if not self.connected:
            return ConnectionStatus(host=self.host, state="needs_login", detail="not connected", login_command=None)
        return ConnectionStatus(host=self.host, state="connected", detail="session held by this studio",
                                master_age_s=time.time() - self.since)

    def _step(self, login_id: str, stage: str) -> dict[str, Any]:
        self.logins[login_id] = stage
        base: dict[str, Any] = {"login_id": login_id, "prompts": [], "instructions": None, "host_key": None}
        if stage == "key":
            return {**base, "state": "confirm_host_key",
                    "host_key": {"type": "ssh-ed25519", "fingerprint": "SHA256:fAkE0dEr3ch0+nOtArEaLkEy/7Qx1v9wZ2b4Lk"}}
        if stage == "password":
            return {**base, "state": "prompt", "prompts": [{"prompt": "Password:", "echo": False}]}
        return {**base, "state": "prompt", "instructions": "Duo two-factor login for you\n\n 1. Duo Push to XXX-XXX-1234",
                "prompts": [{"prompt": "Passcode or option (1-1):", "echo": True}]}

    async def begin_login(self, fresh: bool = False) -> dict[str, Any]:
        """`fresh`: logging a browser in to the studio (CONTRACTS "Logging in to CREDIT Studio"): always asks, even
        when connected, and never trusts a new host key."""
        await asyncio.sleep(0.4)
        login_id = secrets.token_hex(4)
        if fresh and not self.trusted:
            return {"login_id": login_id, "state": "failed", "prompts": [], "host_key": None,
                    "error": f"This is the first connection to {self.host}, so its host key isn't trusted yet; nothing "
                             "was sent. Log in with the one-time link, then Connect there to check the key."}
        if fresh:
            self.fresh.add(login_id)
        elif self.connected:
            return {"login_id": login_id, "state": "connected", "prompts": [], "host_key": None}
        return self._step(login_id, "password" if self.trusted else "key")

    async def continue_login(self, login_id: str, responses: list[str] | None = None,
                             trust_host_key: bool = False, fresh: bool | None = None) -> dict[str, Any]:
        failed = {"login_id": None, "state": "failed", "prompts": [], "host_key": None}
        if fresh is not None and (login_id in self.fresh) != fresh:
            raise ServiceError("not_found", "Unknown or expired login id; start the login again.")
        stage = self.logins.pop(login_id, None)
        if stage is None:
            return {**failed, "error": "This login expired. Start again."}
        await asyncio.sleep(0.5)
        if stage == "key":
            if not trust_host_key:
                return {**failed, "error": "The host key was not trusted."}
            self.trusted = True
            return self._step(login_id, "password")
        if not responses or not responses[0]:
            return {**failed, "error": f"Permission denied (keyboard-interactive) on {self.host}."}
        if stage == "password":
            return self._step(login_id, "duo")
        await asyncio.sleep(1.5)  # the Duo push
        if not self.connected:
            self.connected, self.since = True, time.time()
        done = {"login_id": login_id, "state": "connected", "prompts": [], "host_key": None}
        return {**done, "verified": True} if login_id in self.fresh else done

    async def logout(self) -> None:
        self.connected = False


class TrainerSim:
    """Writes what a CREDIT gen2 trainer with an EventSink writes: progress, per-variable values, tqdm frames,
    epoch rows in training_log.csv, checkpoints and a stop event."""

    def __init__(self, hpc: FakeHPC, run_id: str, batches: int, seed: int, base_loss: float = 0.32):
        self.hpc = hpc
        self.run_id = run_id
        self.batches = batches
        self.rng = random.Random(seed)
        self.base = base_loss
        rj = hpc.run_json(run_id)
        self.save_loc = Path(rj["save_loc"])
        self.epochs_total = int(rj["epochs_total"] or 1)
        self.epochs_per_job = int(rj["epochs_per_job"] or self.epochs_total)
        self.rows: list[dict[str, Any]] = []
        self.best = math.inf
        self.job = 0
        self.epoch = 0
        self.batch = 0
        self.loss_sum = 0.0
        self.window: list[float] = []
        self.last_vars = 0.0

    # ---- curves --------------------------------------------------------------
    def train_loss(self, e: float) -> float:
        return self.base + 2.05 * math.exp(-e / 4.2) + 0.06 * math.exp(-e / 30)

    def valid_loss(self, e: float) -> float:
        return self.base + 0.03 + 1.95 * math.exp(-e / 4.6) + 0.08 * math.exp(-e / 35)

    def var_rmse(self, final: float, scale: float, e: float) -> float:
        return final + (scale - final) * math.exp(-e / 5.0)

    @property
    def jk(self) -> str:
        return self.hpc.job_of(self.run_id, self.job)["job_key"]

    # ---- jobs ----------------------------------------------------------------
    def start_job(self, index: int, node: str) -> None:
        self.job = index
        jk = self.hpc.start_job(self.run_id, index, host=node)
        log = [
            f"INFO credit.applications.train_gen2: job {jk} on {node}, 4 x A100 80GB",
            "INFO credit.trainers: Loading ERA5 1.0deg zarr from /glade/campaign/cisl/aiml/credit/era5_1deg",
            "INFO credit.models: Using model <class 'credit.models.wxformer.CrossFormer'> (114.2 M parameters)",
            "WARNING credit.datasets: valid_years ends at 2020; 2021 files are ignored",
            f"INFO credit.trainers: Resuming at epoch {self.epoch} from {self.save_loc}/checkpoint.pt"
            if self.epoch else "INFO credit.trainers: Starting from scratch",
        ]
        self.hpc.append_log(self.run_id, jk, "\n".join(log) + "\n")
        self.hpc.emit(self.run_id, jk, "proc", "metrics.schema",
                      {"columns": [f"train_rmse/ERA5/{v[0]}" for v in VARS]})

    def end_job(self, reason: str = "epochs_per_job") -> None:
        jk = self.jk
        self.hpc.emit(self.run_id, jk, "proc", "train.stopped", {"reason": reason, "epoch": self.epoch - 1})
        self.hpc.append_log(self.run_id, jk, f"INFO credit.trainers: stopping after epoch {self.epoch - 1} "
                                             f"({reason})\n")
        self.hpc.finish_job(self.run_id, self.job, code=0)

    # ---- batches ---------------------------------------------------------------
    def step(self, n: int, dt_s: float, live: bool = False) -> bool:
        """Advance `n` batches over `dt_s` seconds. Returns True when an epoch ended."""
        jk = self.jk
        ended = False
        for _ in range(n):
            self.batch += 1
            e = self.epoch + self.batch / self.batches
            loss = self.train_loss(e) * (1 + self.rng.gauss(0, 0.035))
            self.window.append(loss)
            self.loss_sum += loss
            if not live:
                self.hpc.clock.advance(dt_s / n)
            if self.batch >= self.batches:
                ended = True
                break
        mean = sum(self.window) / len(self.window)
        loss_epoch = self.loss_sum / self.batch
        lr = 1e-3 * (0.5 * (1 + math.cos(math.pi * min(1.0, (self.epoch + self.batch / self.batches) /
                                                        self.epochs_total))))
        rate = n / max(dt_s, 1e-6)
        self.hpc.emit(self.run_id, jk, "proc", "train.progress", {
            "epoch": self.epoch, "batch": self.batch, "batches": self.batches,
            "loss": {"mean": mean, "min": min(self.window), "max": max(self.window), "n": len(self.window)},
            "loss_epoch": loss_epoch, "metrics": {"acc": {"mean": 0.9 + 0.05 * (1 - math.exp(-self.epoch / 10)),
                                                          "epoch": 0.9}},
            "lr": lr, "grad_norm": 0.8 + 3.0 * math.exp(-self.epoch / 6) + abs(self.rng.gauss(0, 0.15)),
            "samples_per_s": rate * 4})
        self.window = []
        js = self.hpc.jobs[self.hpc.job_of(self.run_id, self.job)["job_id"]]
        used = int((self.hpc.clock() - parse_ts(self.hpc._started_at(self.run_id, jk))).total_seconds())
        js["walltime_used"] = f"{used // 3600:02d}:{used % 3600 // 60:02d}:{used % 60:02d}"
        now = self.hpc.clock().timestamp()
        if ended or now - self.last_vars >= 20:
            e = self.epoch + self.batch / self.batches
            self.hpc.emit(self.run_id, jk, "proc", "train.vars", {
                "epoch": self.epoch, "batch": self.batch,
                "values": [self.var_rmse(f, s, e) * 1.08 * (1 + self.rng.gauss(0, 0.02)) for _, _, f, s in VARS]})
            self.last_vars = now
        pct = int(100 * self.batch / self.batches)
        left = (self.batches - self.batch) / max(rate, 1e-6)
        self.hpc.append_log(self.run_id, jk, f"\rEpoch: {self.epoch} train_loss: {loss_epoch:.6f} lr: {lr:.12f}: "
                                             f"{pct:3d}%|{'#' * (pct // 10):<10}| {self.batch}/{self.batches} "
                                             f"[{_mmss(self.batch / max(rate, 1e-6))}<{_mmss(left)}, "
                                             f"{rate:.2f}it/s]")
        if ended:
            self.end_epoch()
        return ended

    def end_epoch(self) -> None:
        jk = self.jk
        e = self.epoch + 1
        tl, vl = self.loss_sum / self.batches, self.valid_loss(e) * (1 + self.rng.gauss(0, 0.01))
        row: dict[str, Any] = {"epoch": self.epoch, "train_loss": round(tl, 6), "valid_loss": round(vl, 6),
                               "lr": 1e-3 * (0.5 * (1 + math.cos(math.pi * e / self.epochs_total)))}
        for col, _, final, scale in VARS:
            row[f"train_rmse/ERA5/{col}"] = round(self.var_rmse(final, scale, e) * 1.05, 5)
        for col, _, final, scale in VARS:
            row[f"valid_rmse/ERA5/{col}"] = round(self.var_rmse(final, scale, e) * (1 + self.rng.gauss(0, 0.01)), 5)
        self.rows.append(row)
        self.hpc.append_log(self.run_id, jk, f"\nINFO credit.trainers: epoch {self.epoch} train_loss {tl:.4f} "
                                             f"valid_loss {vl:.4f}\n")
        self.hpc.emit(self.run_id, jk, "proc", "train.epoch", {"epoch": self.epoch, "row": row})
        self.hpc.write_csv(self.run_id, self.rows)
        ck = self.save_loc / "checkpoint.pt"
        ck.write_bytes(b"\0" * 4096)
        self.hpc.emit(self.run_id, jk, "proc", "checkpoint.saved", {"path": str(ck), "epoch": self.epoch,
                                                                     "kind": "latest"})
        if vl < self.best:
            self.best = vl
            bk = self.save_loc / "best_checkpoint.pt"
            bk.write_bytes(b"\0" * 4096)
            self.hpc.emit(self.run_id, jk, "proc", "checkpoint.saved", {"path": str(bk), "epoch": self.epoch,
                                                                         "kind": "best"})
        self.epoch += 1
        self.batch = 0
        self.loss_sum = 0.0

    def history(self, epochs: int, epoch_s: float, steps_per_epoch: int = 12) -> None:
        """Write `epochs` complete epochs in the past (the clock must have been rewound)."""
        for _ in range(epochs):
            per = self.batches // steps_per_epoch
            while not self.step(min(per, self.batches - self.batch), epoch_s / steps_per_epoch):
                pass


def inits(first: datetime, n: int) -> list[str]:
    """`n` daily init times from `first`, ISO 8601 like `rollout_gen2.py`'s pandas timestamps."""
    return [(first + timedelta(days=i)).isoformat() for i in range(n)]


class RolloutSim:
    """Writes what `rollout_gen2.py` with an EventSink writes: `rollout.progress` before the first forecast and after
    each one, a log line per init, and NetCDF stubs under `<save_loc>/forecasts/`."""

    def __init__(self, hpc: FakeHPC, run_id: str, init_times: list[str], node: str, steps: int = 40):
        self.hpc, self.run_id, self.inits, self.steps = hpc, run_id, init_times, steps
        self.done = 0
        self.save_loc = Path(hpc.run_json(run_id)["save_loc"])
        self.checkpoint = str(self.save_loc / "checkpoint.pt")
        jk = hpc.start_job(run_id, 1, host=node)
        hpc.append_log(run_id, jk, "\n".join([
            f"INFO rollout_gen2: job {jk} on {node}, 1 x A100 40GB",
            f"INFO credit.models: Loading weights from {self.checkpoint}",
            f"INFO rollout_gen2: Rank 0/1: {len(init_times)} init time(s), {steps} steps each",
        ]) + "\n")  # fmt: skip
        hpc.rollout_progress(run_id, 1, 0, len(init_times), None, steps, self.range, self.checkpoint)

    @property
    def range(self) -> tuple[str, str]:
        return self.inits[0], self.inits[-1]

    def step(self, dt_s: float = 0.0, live: bool = False) -> bool:
        """Write the next forecast (`dt_s` seconds after the last one). Returns False once all are written."""
        if self.done >= len(self.inits):
            return False
        if not live:
            self.hpc.clock.advance(dt_s)
        self.done += 1
        self.hpc.rollout_forecast(self.run_id, 1, self.inits[self.done - 1], self.done, len(self.inits), self.steps,
                                  self.range, self.checkpoint, lead_hours=(6, 240))  # fmt: skip
        job = self.hpc.job_of(self.run_id, 1)
        used = int((self.hpc.clock() - parse_ts(self.hpc._started_at(self.run_id, job["job_key"]))).total_seconds())
        self.hpc.jobs[job["job_id"]]["walltime_used"] = f"{used // 3600:02d}:{used % 3600 // 60:02d}:{used % 60:02d}"
        return self.done < len(self.inits)


def _mmss(s: float) -> str:
    s = max(0, int(s))
    return f"{s // 60:02d}:{s % 60:02d}"


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def build(hpc: FakeHPC) -> dict[str, Any]:
    """Write every scenario into the fake HPC. Returns what the live loop needs."""
    clock: LiveClock = hpc.clock  # type: ignore[assignment]
    scratch = hpc.home / "scratch"
    configs = hpc.home / "configs"
    configs.mkdir(parents=True, exist_ok=True)

    def make(name: str, model: str, epochs: int, num_epoch: int, walltime: str, jobs: int, kind: str = "train",
             save_loc: Path | None = None) -> str:
        sl = save_loc or scratch / name
        sl.mkdir(parents=True, exist_ok=True)
        cfg = sl / "config.yml"
        if not cfg.exists():
            text = config_yaml(sl, name, model, epochs, num_epoch, walltime)
            cfg.write_text(text)
            (configs / f"{name}.yml").write_text(text)
            (sl / "model.yml").write_text(text)
        return hpc.create_run(kind=kind, name=name, jobs=jobs, epochs_total=epochs, epochs_per_job=num_epoch,
                              walltime=walltime, save_loc=str(sl), created_by="cli")

    # 1. fuxi_6h_baseline: trained (4 days ago), then rolled out.
    clock.rewind(5 * 86400)
    fuxi = make("fuxi_6h_baseline", "fuxi", 12, 12, "12:00:00", 1)
    sim = TrainerSim(hpc, fuxi, batches=1000, seed=4, base_loss=0.29)
    clock.advance(600)
    sim.start_job(1, "casper27")
    sim.history(12, 3000)
    sim.end_job("completed")
    clock.advance(3 * 3600)
    roll = make("fuxi_6h_baseline", "fuxi", 12, 12, "04:00:00", 1, kind="rollout", save_loc=scratch / "fuxi_6h_baseline")
    clock.advance(900)
    done = RolloutSim(hpc, roll, inits(datetime(2020, 1, 1), 30), node="casper31")
    while done.step(dt_s=300):
        pass
    hpc.finish_job(roll, 1, code=0)

    # 2. era5_crossformer_dbg: OOM in the first epoch (2 days ago).
    clock.offset = timedelta(days=-2)
    dbg = make("era5_crossformer_dbg", "crossformer", 20, 10, "02:00:00", 2)
    sim = TrainerSim(hpc, dbg, batches=1000, seed=5)
    clock.advance(1200)
    sim.start_job(1, "casper12")
    for _ in range(3):
        sim.step(40, 120)
    tb = ("Traceback (most recent call last):\n"
          '  File "/glade/u/home/fakeuser/miles-credit/applications/train_gen2.py", line 412, in <module>\n'
          "    trainer.fit(conf, model, optimizer, scheduler)\n"
          '  File "/glade/u/home/fakeuser/miles-credit/credit/trainers/base_trainer.py", line 388, in train_one_epoch\n'
          "    loss.backward()\n"
          "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 3.17 GiB. GPU 0 has a total capacity of "
          "39.39 GiB of which 1.02 GiB is free.\n")
    hpc.append_log(dbg, sim.jk, "\n" + tb)
    hpc.error(dbg, 1, "torch.OutOfMemoryError", "CUDA out of memory. Tried to allocate 3.17 GiB.", tb)
    hpc.finish_job(dbg, 1, code=1)

    # 3. hrrr_conus_unet: job 2 of 6 hit walltime during epoch 20 (about a day ago).
    clock.offset = timedelta(hours=-30)
    hrrr = make("hrrr_conus_unet", "unet", 60, 10, "12:00:00", 6)
    sim = TrainerSim(hpc, hrrr, batches=1000, seed=3, base_loss=0.42)
    clock.advance(1800)
    sim.start_job(1, "casper08")
    sim.history(10, 4000)
    sim.end_job()
    clock.advance(1500)
    sim.start_job(2, "casper19")
    sim.history(10, 4000)
    for _ in range(9):
        sim.step(97, 300)
    hpc.signal_job(hrrr, 2, walltime=True)
    hpc.append_log(hrrr, sim.jk, "\n=>> PBS: job killed: walltime 43216 exceeded limit 43200\n")

    # 4. wxformer_1deg_v3: training now, job 4 of 10.
    # Rewind so the history ends about now: 3 jobs of 10 one-hour epochs, then 4 epochs of job 4.
    clock.offset = -timedelta(seconds=600 + 3 * (10 * 3600 + 400) + 4 * 3600 + 120)
    wx = make("wxformer_1deg_v3", "wxformer", 100, 10, "12:00:00", 10)
    live = TrainerSim(hpc, wx, batches=400, seed=1)
    clock.advance(600)
    for job in (1, 2, 3):
        live.start_job(job, f"casper{20 + job:02d}")
        live.history(10, 3600, steps_per_epoch=8)
        live.end_job()
        clock.advance(400)
    live.start_job(4, "casper24")
    live.history(4, 3600, steps_per_epoch=8)
    clock.offset = timedelta(0)  # from here on, real time
    for _ in range(12):
        live.step(10, 1.0, live=True)

    # 5. crossformer_025deg_ft: submitted a few minutes ago, waiting in the queue.
    clock.offset = timedelta(minutes=-6)
    cf = make("crossformer_025deg_ft", "crossformer", 80, 10, "12:00:00", 8)
    clock.offset = timedelta(0)
    eta = (datetime.now(UTC) + timedelta(minutes=47)).isoformat().replace("+00:00", "Z")
    hpc.set_job(cf, 1, estimated_start=eta, comment="Not Running: Insufficient amount of resource: ngpus")

    # 6. fuxi_6h_baseline again: a summer rollout from the same checkpoint, started a few minutes ago, 6 of 48 written.
    clock.offset = timedelta(minutes=-4)
    summer = make("fuxi_6h_baseline", "fuxi", 12, 12, "04:00:00", 1, kind="rollout",
                  save_loc=scratch / "fuxi_6h_baseline")
    clock.advance(20)
    rolling = RolloutSim(hpc, summer, inits(datetime(2020, 7, 1), 48), node="casper33")
    for _ in range(6):
        rolling.step(dt_s=35)
    clock.offset = timedelta(0)
    return {"live": live, "wx": wx, "hrrr": hrrr, "rolling": rolling}


def build_derecho(hpc: FakeHPC) -> None:
    """One finished experiment on derecho, visible once you Connect."""
    clock: LiveClock = hpc.clock  # type: ignore[assignment]
    clock.offset = timedelta(days=-3)
    sl = hpc.home / "scratch" / "stormer_1deg_ablation"
    sl.mkdir(parents=True, exist_ok=True)
    (sl / "config.yml").write_text(config_yaml(sl, "stormer_1deg_ablation", "stormer", 8, 8, "12:00:00", "derecho"))
    rid = hpc.create_run(name="stormer_1deg_ablation", jobs=1, epochs_total=8, epochs_per_job=8, save_loc=str(sl),
                         target={"cluster": "derecho", "server": "desched1", "queue": "main", "account": "NAML0001"})
    sim = TrainerSim(hpc, rid, batches=500, seed=9, base_loss=0.35)
    sim.start_job(1, "dec0412")
    sim.history(8, 2400)
    sim.end_job("completed")
    clock.offset = timedelta(0)


async def simulate(live: TrainerSim, stop: asyncio.Event) -> None:
    """Advance the running experiment in real time: 10 batches a second, a 40-second epoch."""
    while not stop.is_set():
        await asyncio.sleep(1.0)
        if live.epoch >= live.epochs_total:
            return
        if live.hpc.online and live.step(10, 1.0, live=True) and live.epoch % live.epochs_per_job == 0:
            live.end_job()
            await asyncio.sleep(8)
            live.start_job(live.job + 1, f"casper{20 + live.job + 1:02d}")


async def simulate_rollout(sim: RolloutSim, stop: asyncio.Event) -> None:
    """Advance the running rollout in real time: one more init every 20-40 seconds, then the job ends."""
    rng = random.Random(7)
    while not stop.is_set():
        await asyncio.sleep(rng.uniform(20, 40))
        if not sim.hpc.online:
            continue
        if not sim.step(live=True):
            sim.hpc.append_log(sim.run_id, sim.hpc.job_of(sim.run_id, 1)["job_key"],
                               f"INFO rollout_gen2: {len(sim.inits)} forecasts written to {sim.save_loc}/forecasts\n")
            sim.hpc.finish_job(sim.run_id, 1, code=0)
            return


async def ask_like_claude(service: Service, hrrr: str) -> None:
    """Queue the approvals Claude would: resume the stopped run, and an edit to its config."""
    for _ in range(100):
        if service._started:
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(1.5)  # let the first sync land
    with contextlib.suppress(Exception):
        await service.sync(host="casper")
    async def did(tool: str, **kwargs: Any) -> None:  # what the MCP face logs for each of Claude's tool calls
        await service.record_activity("agent", "tool", **_tool_activity(tool, kwargs))

    try:
        await did("list_runs")
        await did("get_run", run_id=hrrr)
        await did("get_run_logs", run_id=hrrr)
        plan = await service.resume_run(hrrr, options={"chain": 4})
        await did("resume_run", run_id=hrrr)
        await service.request_approval("start_run", {"plan_id": plan.plan_id}, requested_by="claude")
        snap = await service.get_run(hrrr, max_age_s=None)
        cfg = snap.config or ""
        text = await service.read_config(cfg, host="casper")
        await did("read_config", path=cfg)
        await did("edit_config", path=cfg)
        await service.request_approval("edit_config", {
            "path": cfg, "host": "casper", "if_sha256": text.sha256,
            "ops": [{"op": "set", "path": "trainer.num_epoch", "value": 6},
                    {"op": "set", "path": "pbs.walltime", "value": "12:00:00"}]}, requested_by="claude")
    except Exception as e:  # noqa: BLE001 - a demo nicety: report and carry on
        print(f"fake-studio: could not queue the demo approvals: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--root", default=str(HERE.parent / ".fake-studio"), help="state dir (rebuilt unless --offline)")
    p.add_argument("--offline", action="store_true", help="keep the last state; casper is unreachable")
    p.add_argument("--no-approvals", action="store_true", help="don't queue the demo approvals")
    args = p.parse_args()

    root = Path(args.root).resolve()
    if not args.offline and root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    home = root / "studio-home"
    clock = LiveClock()
    hpc = demo_hpc(root / "casper", clock, "casper-login1")
    derecho = demo_hpc(root / "derecho", clock, "derecho5")
    built: dict[str, Any] = {}
    if args.offline:
        hpc.online = False
    else:
        built = build(hpc)
        build_derecho(derecho)
    hpc.policy = derecho.policy = BUDGETS  # set after the history, so the seeded GPU-hours fall in the last 24 h

    session = FakeLoginSession("derecho", derecho)
    service = Service(home=home, transports={
        "casper": FakeTransport("casper", hpc),
        "derecho": InprocTransport(session, session, is_studio=lambda: True),
    }, studio=True)
    service.settings.default_host = "casper"
    token = ensure_token(home)
    app = create_app(service, token, port=args.port)
    url = link_url(args.port, "127.0.0.1")

    def link() -> None:
        print(f"CREDIT Studio (fake HPC): {url}/login?t={app.state.login_codes.issue()}", flush=True)

    link()
    print("  one-time link, 10 minutes. Commands: offline | online | link | show [note] | guide | quit", flush=True)

    import uvicorn

    async def run() -> None:
        stop = asyncio.Event()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning",
                                               access_log=False))
        tasks = [asyncio.create_task(server.serve())]
        if built:
            tasks.append(asyncio.create_task(simulate(built["live"], stop)))
            tasks.append(asyncio.create_task(simulate_rollout(built["rolling"], stop)))
            if not args.no_approvals:
                tasks.append(asyncio.create_task(ask_like_claude(service, built["hrrr"])))
        loop = asyncio.get_running_loop()

        def commands() -> None:
            for line in sys.stdin:
                cmd = line.strip()
                if cmd == "offline":
                    hpc.online = False
                    hpc.drop_streams()
                    print("casper is now unreachable", flush=True)
                elif cmd == "online":
                    hpc.online = True
                    print("casper is reachable again", flush=True)
                elif cmd in ("link", ""):
                    link()
                elif cmd.split(" ", 1)[0] == "show" and built:
                    note = cmd[5:].strip() or "The validation loss is still falling; worth letting it run."
                    fut = asyncio.run_coroutine_threadsafe(
                        service.show_in_studio(run_id=built["wx"], tab="training", note=note), loop)
                    res = fut.result(10)
                    print("shown" if res.get("gui_open") else "sent, but no browser tab is showing the studio",
                          flush=True)
                elif cmd == "guide" and built:  # Claude's guide_user: walk to the epochs setting and Save
                    live = built["wx"]
                    steps = [GuideStepIn(target="experiment", run_id=live, note="This is the run that's training."),
                             GuideStepIn(target="tab:setup", run_id=live),
                             GuideStepIn(target="field:trainer.num_epoch", run_id=live,
                                         note="Fewer epochs per job fits the 12 h walltime."),
                             GuideStepIn(target="button:save", run_id=live)]
                    asyncio.run_coroutine_threadsafe(service.set_guide(steps), loop).result(10)
                    print("guide set: 4 steps", flush=True)
                elif cmd == "quit":
                    loop.call_soon_threadsafe(stop.set)
                    server.should_exit = True
                    return

        if sys.stdin.isatty():
            threading.Thread(target=commands, daemon=True).start()
        await tasks[0]
        stop.set()
        for t in tasks[1:]:
            t.cancel()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())


if __name__ == "__main__":
    main()
