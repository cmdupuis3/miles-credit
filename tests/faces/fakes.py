"""An in-memory `ServiceAPI` for exercising the faces without core or HPC.

Canned data: one host (`casper`), a running train run and a completed rollout run, a handful of
events, docs pages and an example config. Behaviour knobs:

- `fake.raise_on["start_run"] = ServiceError(...)` makes that method raise.
- `fake.connection = "needs_login"` makes every HPC-acting method raise `needs_login`.
- `await fake.emit(type, run_id=..., data=...)` appends a LocalEvent and pushes it to live subscribers.
- `fake.live = False` makes `subscribe()` stop after the replay (so finite SSE responses can be tested).
- `fake.calls` records (method, kwargs) for assertions.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

from credit_mcp.models import (
    ActivityEntry,
    ActivityPage,
    CancelResult,
    Checkpoint,
    CheckResult,
    ConfigText,
    ConnectionStatus,
    Diagnosis,
    EditOp,
    EditResult,
    EpochTail,
    GuideState,
    GuideStep,
    GuideStepIn,
    EventPage,
    FileEntry,
    Finding,
    HostInfo,
    JobView,
    Listing,
    LocalEvent,
    Logs,
    Metrics,
    OutputFile,
    Outputs,
    Plan,
    PlanJob,
    Progress,
    RunSnapshot,
    StudioContext,
    StudioFocus,
    SyncReport,
    WaitResult,
)
from credit_mcp.service_api import ServiceError


async def say_yes(context, params):
    """An MCP client whose user accepts every in-chat confirmation form."""
    from mcp_types import ElicitResult

    return ElicitResult(action="accept", content={"confirm": True})


async def say_no(context, params):
    from mcp_types import ElicitResult

    return ElicitResult(action="accept", content={"confirm": False})

NOW = datetime(2026, 10, 30, 15, 40, 0, tzinfo=UTC)
TRAIN_ID = "train-20261030T153207-a1b2"
ROLLOUT_ID = "rollout-20261029T080000-c3d4"
LOGIN_CMD = "ssh -o ControlMaster=yes -o ControlPath=/home/u/.credit-mcp/cm-%C -o ControlPersist=8h -fN casper"
REPO = "/glade/u/home/u/miles-credit"

EXAMPLE_YAML = """# CREDIT gen2 starter
save_loc: /glade/derecho/scratch/u/CREDIT_runs/example
trainer:
  type: gen2
  epochs: 100
  num_epoch: 10
"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeService:
    def __init__(self) -> None:
        self.started = False
        self.transport = "ssh"  # "inproc": mutating tools go through approvals
        self.approvals: dict[str, dict[str, Any]] = {}
        self.auto_decide: bool | None = None  # approve/reject as soon as requested (a person in the studio)
        self.connection = "connected"
        self.live = True
        self.raise_on: dict[str, ServiceError] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.activity: list[dict[str, Any]] = []  # the studio's activity log; not in `calls` (every tool adds one)
        self.seen = 0
        self.focus: dict[str, Any] | None = None
        self.shown: list[dict[str, Any]] = []
        self.guide = GuideState()
        self.plans: dict[str, Plan] = {}
        self.files: dict[str, str] = {
            "/glade/work/u/exp/config.yml": EXAMPLE_YAML,
            f"{REPO}/config/gen_2/examples/example-v2026.2.yml": EXAMPLE_YAML,
            f"/glade/derecho/scratch/u/CREDIT_runs/wx/.credit/runs/{TRAIN_ID}/config.yml": EXAMPLE_YAML,
        }
        self.docs = {
            "getting_started": "# Getting started\nInstall CREDIT and run credit init to create a config.",
            "gen2_overview": "# Gen2 overview\nGen2 nests data under data.source. Rollout reads the inference block.",
            "training": "# Training\nUse credit submit with --chain to run many epochs. Checkpoints are saved.",
        }
        self.runs: dict[str, RunSnapshot] = {
            TRAIN_ID: RunSnapshot(
                run_id=TRAIN_ID,
                host="casper",
                name="wxformer_1deg_v3",
                kind="train",
                state="running",
                detail="Epoch 34 of 100 · job 4 of 10",
                created=NOW - timedelta(days=2),
                created_by="cli",
                config="/glade/work/u/exp/config.yml",
                save_loc="/glade/derecho/scratch/u/CREDIT_runs/wx",
                run_dir=f"/glade/derecho/scratch/u/CREDIT_runs/wx/.credit/runs/{TRAIN_ID}",
                target={"scheduler": "pbs", "cluster": "derecho", "gpus": 4, "nodes": 1},
                epochs_total=100,
                epochs_per_job=10,
                jobs=[
                    JobView(index=4, job_id="5875448.desched1", job_key="5875448", state="running",
                            walltime_used="07:12:03", walltime_limit="12:00:00"),
                ],
                progress=Progress(epoch=34, batch=1200, batches=5000, loss=0.412, loss_epoch=0.455, lr=3.1e-4,
                                  updated_at=NOW),
                latest_epoch={"epoch": 33, "train_loss": 0.46, "valid_loss": 0.48, "valid_rmse/ERA5/VAR_2T": 1.2},
                epoch_tail=EpochTail(metric="valid_loss", epochs=[31, 32, 33], values=[0.5, 0.49, 0.48]),
                best={"epoch": 33, "metric": "valid_loss", "value": 0.48},
                last_checkpoint=Checkpoint(path="/glade/derecho/scratch/u/CREDIT_runs/wx/checkpoint.pt", epoch=33,
                                           kind="latest"),
                as_of=NOW,
                stale=False,
                cli=f"credit status {TRAIN_ID}",
            ),
            ROLLOUT_ID: RunSnapshot(
                run_id=ROLLOUT_ID,
                host="casper",
                name="wxformer_rollout",
                kind="rollout",
                state="completed",
                detail="40 steps written",
                created=NOW - timedelta(days=3),
                as_of=NOW - timedelta(minutes=10),
                stale=True,
            ),
        }
        self.events: list[LocalEvent] = []
        self._seq = 0
        self._subscribers: list[tuple[asyncio.Queue[LocalEvent], set[str] | None, set[str] | None]] = []
        for etype, data in [
            ("run.created", {"kind": "train", "created_by": "cli"}),
            ("job.started", {"host": "dec0123"}),
            ("train.epoch", {"epoch": 33, "row": {"train_loss": 0.46, "valid_loss": 0.48}}),
            ("checkpoint.saved", {"path": "/x/checkpoint.pt", "epoch": 33, "kind": "latest"}),
        ]:
            self._append(etype, TRAIN_ID, data)
        self._append("run.created", ROLLOUT_ID, {"kind": "rollout", "created_by": "cli"})

    # ---- helpers -------------------------------------------------------------
    def _append(self, type: str, run_id: str | None, data: dict[str, Any]) -> LocalEvent:
        self._seq += 1
        ev = LocalEvent(seq=self._seq, run_id=run_id, host="casper", ts=NOW + timedelta(seconds=self._seq),
                        type=type, data=data)
        self.events.append(ev)
        return ev

    async def emit(self, type: str, run_id: str | None = None, data: dict[str, Any] | None = None) -> LocalEvent:
        ev = self._append(type, run_id, data or {})
        for q, runs, types in list(self._subscribers):
            if _match(ev, runs, types):
                q.put_nowait(ev)
        await asyncio.sleep(0)
        return ev

    def _record(self, method: str, **kwargs: Any) -> None:
        self.calls.append((method, kwargs))
        if method in self.raise_on:
            raise self.raise_on[method]

    def _need_hpc(self, method: str, **kwargs: Any) -> None:
        self._record(method, **kwargs)
        if self.connection == "needs_login":
            raise ServiceError("needs_login", "No live SSH connection to casper.",
                               fix=f"Run this in a terminal, then retry: {LOGIN_CMD}",
                               data={"host": "casper", "login_command": LOGIN_CMD})

    def _run(self, run_id: str) -> RunSnapshot:
        if run_id not in self.runs:
            raise ServiceError("unknown_run", f"No run {run_id!r}.", fix="Call list_runs to see known runs.")
        return self.runs[run_id]

    # ---- lifecycle -------------------------------------------------------------
    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    # ---- hosts -----------------------------------------------------------------
    def hosts(self) -> list[HostInfo]:
        return [HostInfo(name="casper", transport="ssh", ssh="casper", python="/glade/u/home/u/.conda/envs/credit/bin/python",
                         default=True)]

    def default_host(self) -> str:
        return "casper"

    async def connection_status(self, host: str | None = None) -> list[ConnectionStatus]:
        self._record("connection_status", host=host)
        if self.connection == "needs_login":
            return [ConnectionStatus(host="casper", state="needs_login", detail="ControlMaster not running",
                                     login_command=LOGIN_CMD)]
        return [ConnectionStatus(host="casper", state=self.connection, master_age_s=120.0,
                                 remote={"credit_version": "2026.2", "system": "casper"})]

    # ---- in-process login and delegation (A7) ---------------------------------------
    async def begin_login(self, host: str) -> dict[str, Any]:
        self._record("begin_login", host=host)
        return {"login_id": "login-fake", "state": "prompt", "prompts": [{"prompt": "Password: ", "echo": False}],
                "instructions": "", "host_key": None}

    async def continue_login(self, host: str, login_id: str, responses: list[str] | None = None,
                             trust_host_key: bool = False) -> dict[str, Any]:
        self._record("continue_login", host=host, login_id=login_id, n_responses=len(responses or []),
                     trust_host_key=trust_host_key)
        if login_id != "login-fake":
            raise ServiceError("not_found", "Unknown or expired login id; start the login again.")
        self.connection = "connected"
        return {"login_id": login_id, "state": "connected", "prompts": [], "instructions": "", "host_key": None}

    async def logout(self, host: str) -> None:
        self._record("logout", host=host)
        self.connection = "needs_login"

    async def remote_call(self, host: str, verb: str, request: dict[str, Any] | None = None,
                          timeout_s: float | None = None) -> dict[str, Any]:
        self._need_hpc("remote_call", host=host, verb=verb)
        return {"ok": True, "protocol": 1, "result": {"verb": verb, "request": request or {}}}

    async def describe_system(self, host: str | None = None) -> dict[str, Any]:
        self._need_hpc("describe_system", host=host)
        return {"host": "casper", "system": "casper", "credit_version": "2026.2", "user": "u",
                "schedulers": {"pbs": True, "slurm": False}, "repo_root": REPO,
                "allowed_roots": ["/glade/u/home/u", "/glade/work/u"]}

    # ---- learn -----------------------------------------------------------------
    async def list_components(self, host: str | None = None, kind: str | None = None) -> dict[str, Any]:
        self._need_hpc("list_components", host=host, kind=kind)
        kinds = {"models": ["wxformer", "crossformer"], "trainers": ["gen2"], "losses": ["mse", "variable-total-loss"]}
        return {"kinds": {kind: kinds.get(kind, [])} if kind else kinds}

    async def describe_component(self, kind: str, key: str, host: str | None = None) -> dict[str, Any]:
        self._need_hpc("describe_component", kind=kind, key=key, host=host)
        if key not in ("wxformer", "crossformer", "gen2", "mse"):
            raise ServiceError("not_found", f"No {kind} named {key!r}.")
        return {"kind": kind, "key": key, "class": "CrossFormer", "module": "credit.models.crossformer",
                "doc": "A vision transformer for weather.",
                "params": [{"name": "dim", "default": 64, "annotation": "int", "required": False}]}

    async def list_docs(self, host: str | None = None) -> list[str]:
        self._need_hpc("list_docs", host=host)
        return list(self.docs)

    async def read_doc(self, page: str, host: str | None = None) -> str:
        self._need_hpc("read_doc", page=page, host=host)
        if page not in self.docs:
            raise ServiceError("not_found", f"No docs page {page!r}.")
        return self.docs[page]

    # ---- configs ---------------------------------------------------------------
    async def check_config(self, path: str | None = None, yaml_text: str | None = None, deep: bool = False,
                           host: str | None = None) -> CheckResult:
        self._need_hpc("check_config", path=path, yaml_text=yaml_text, deep=deep, host=host)
        return CheckResult(config=path, errors=0, warnings=1,
                           findings=[Finding(severity="warning", where="trainer.thread_workers",
                                             message="8 workers with prefetch_factor 4 may exhaust RAM",
                                             fix="Set trainer.thread_workers: 4")],
                           derived={"channels_in": 70, "steps_per_epoch": 5000, "n_jobs": 10},
                           cli=f"credit check -c {path}")

    async def read_config(self, path: str, host: str | None = None) -> ConfigText:
        self._need_hpc("read_config", path=path, host=host)
        if path not in self.files:
            raise ServiceError("not_found", f"{path} does not exist.")
        text = self.files[path]
        return ConfigText(host="casper", path=path, text=text, sha256=_sha(text))

    async def edit_config(self, path: str, ops: list[EditOp], write: bool = True, if_sha256: str | None = None,
                          check: bool = True, host: str | None = None) -> EditResult:
        ops = [o if isinstance(o, EditOp) else EditOp.model_validate(o) for o in ops]  # an approval stores dicts
        self._need_hpc("edit_config", path=path, ops=ops, write=write, if_sha256=if_sha256, check=check, host=host)
        if path not in self.files:
            raise ServiceError("not_found", f"{path} does not exist.")
        if if_sha256 is not None and if_sha256 != _sha(self.files[path]):
            raise ServiceError("conflict", "The file changed since you read it.", fix="Re-read it and retry.")
        diff = "\n".join(f"+ {op.path}: {op.value!r}" for op in ops)
        new = self.files[path] + "".join(f"# {op.op} {op.path}={op.value!r}\n" for op in ops)
        if write:
            self.files[path] = new
        chk = await self.check_config(path=path) if check else None
        return EditResult(host="casper", path=path, diff=diff, written=write, sha256=_sha(new), check=chk)

    async def write_config(self, path: str, text: str, if_sha256: str | None = None, check: bool = True,
                           host: str | None = None) -> EditResult:
        self._need_hpc("write_config", path=path, text=text, if_sha256=if_sha256, check=check, host=host)
        if if_sha256 is None and path in self.files:
            raise ServiceError("conflict", f"{path} already exists.", fix="Pass if_sha256 or pick another path.")
        self.files[path] = text
        return EditResult(host="casper", path=path, diff=f"+++ {path}", written=True, sha256=_sha(text),
                          check=await self.check_config(path=path) if check else None)

    async def create_config(self, path: str, state: dict[str, Any], write: bool = True,
                            host: str | None = None) -> EditResult:
        self._need_hpc("create_config", path=path, state=state, write=write, host=host)
        text = EXAMPLE_YAML
        if write:
            self.files[path] = text
        return EditResult(host="casper", path=path, diff=f"+++ {path}", written=write, sha256=_sha(text))

    async def list_examples(self, host: str | None = None) -> list[str]:
        self._need_hpc("list_examples", host=host)
        prefix = f"{REPO}/config/gen_2/examples/"
        return [p[len(prefix):] for p in self.files if p.startswith(prefix)]

    async def read_example(self, name: str, host: str | None = None) -> str:
        self._need_hpc("read_example", name=name, host=host)
        src = f"{REPO}/config/gen_2/examples/{name}"
        if src not in self.files:
            raise ServiceError("not_found", f"No example {name!r}.", fix="Call list_examples.")
        return self.files[src]

    async def copy_template(self, name: str, dest: str, check: bool = True, host: str | None = None) -> EditResult:
        self._need_hpc("copy_template", name=name, dest=dest, check=check, host=host)
        src = f"{REPO}/config/gen_2/examples/{name}"
        if src not in self.files:
            raise ServiceError("not_found", f"No example {name!r}.", fix="Call list_examples.")
        return await self.write_config(dest, self.files[src], check=check)

    async def convert_config(self, path: str, output: str | None = None, answers: dict[str, Any] | None = None,
                             host: str | None = None) -> EditResult:
        self._need_hpc("convert_config", path=path, output=output, answers=answers, host=host)
        raise ServiceError("unsupported", "convert is not available on this CREDIT version.",
                           fix="Run `credit convert -c <config>` in a terminal on the HPC host.")

    # ---- runs ------------------------------------------------------------------
    async def plan_run(self, kind, config, scheduler="pbs", cluster=None, options=None, host=None) -> Plan:
        self._need_hpc("plan_run", kind=kind, config=config, scheduler=scheduler, cluster=cluster,
                       options=options, host=host)
        n = len(self.plans) + 1
        plan = Plan(
            plan_id=f"plan-{n:012x}", host="casper", expires_at=NOW + timedelta(minutes=30),
            run_id=f"{kind}-20261030T160000-{n:04x}", run_dir="/glade/derecho/scratch/u/CREDIT_runs/wx/.credit/runs/x",
            kind=kind, name="wxformer_1deg_v4", config=config, config_sha256="abc", save_loc="/glade/x",
            target={"scheduler": scheduler, "cluster": cluster or "derecho", "gpus": 4, "walltime": "12:00:00"},
            epochs_total=100, epochs_per_job=10,
            jobs=[PlanJob(index=i, script="#!/bin/bash\n#PBS -l walltime=12:00:00\n", config=config,
                          depends_on_index=i - 1 if i > 1 else None) for i in (1, 2)],
            warnings=["walltime may be short for 10 epochs"], gpu_hours_estimate=960.0,
            cli=f"credit submit --cluster {cluster or 'derecho'} -c {config} --gpus 4 --chain 10",
        )
        self.plans[plan.plan_id] = plan
        return plan

    async def start_run(self, plan_id: str, created_by: str = "mcp", confirm_gpu_hours=None, pinned=None
                        ) -> RunSnapshot:
        self._need_hpc("start_run", plan_id=plan_id, created_by=created_by,
                       **({"confirm_gpu_hours": confirm_gpu_hours} if confirm_gpu_hours is not None else {}))
        if plan_id not in self.plans:
            raise ServiceError("plan_expired", f"Plan {plan_id} is unknown or expired.", fix="Call plan_run again.")
        plan = self.plans.pop(plan_id)
        snap = RunSnapshot(run_id=plan.run_id, host=plan.host, name=plan.name, kind=plan.kind, state="queued",
                           detail="Job 1 of 2 queued", created=NOW, created_by=created_by, config=plan.config,
                           as_of=NOW, cli=plan.cli)
        self.runs[snap.run_id] = snap
        await self.emit("run.added", snap.run_id)
        return snap

    async def resume_run(self, run_id: str, options: dict[str, Any] | None = None) -> Plan:
        self._need_hpc("resume_run", run_id=run_id, options=options)
        run = self._run(run_id)
        plan = await self.plan_run(run.kind, run.config or "/glade/work/u/exp/config.yml",
                                   options={**(options or {}), "resume_from": run_id})
        plan.parent_run_id = run_id
        return plan

    async def cancel_run(self, run_id: str, scope: str = "all") -> CancelResult:
        self._need_hpc("cancel_run", run_id=run_id, scope=scope)
        run = self._run(run_id)
        return CancelResult(run_id=run_id, cancelled=[j.job_id for j in run.jobs])

    async def adopt_run(self, save_loc, config=None, kind="train", name=None, job_ids=None, scheduler="pbs",
                        host=None) -> RunSnapshot:
        self._need_hpc("adopt_run", save_loc=save_loc, config=config, kind=kind, name=name, job_ids=job_ids)
        snap = RunSnapshot(run_id=f"{kind}-20261001T000000-ffff", host="casper", name=name or "adopted", kind=kind,
                           state="unknown", save_loc=save_loc, as_of=NOW)
        self.runs[snap.run_id] = snap
        return snap

    # ---- approvals (S4): in memory; `transport` decides whether faces route through them ----
    def approval_host(self, action, args):
        return "casper"

    def host_transport(self, host):
        return self.transport

    async def request_approval(self, action, args, requested_by="mcp"):
        self._record("request_approval", action=action, args=args)
        aid = f"appr-{len(self.approvals) + 1:012d}"
        self.approvals[aid] = {"approval_id": aid, "action": action, "host": "casper", "args": dict(args),
                               "summary": {"title": f"{action} {args}"}, "state": "pending", "result": None,
                               "error": None, "requested_by": requested_by}
        if self.auto_decide is not None:
            await self.decide_approval(aid, self.auto_decide)
        return dict(self.approvals[aid])

    async def get_approval(self, approval_id):
        if approval_id not in self.approvals:
            raise ServiceError("not_found", f"Unknown approval {approval_id!r}")
        return dict(self.approvals[approval_id])

    async def list_approvals(self, states=None):
        return [dict(a) for a in self.approvals.values() if not states or a["state"] in states]

    async def decide_approval(self, approval_id, approve, confirm_gpu_hours=None, decided_by="studio"):
        a = self.approvals[approval_id]
        if a["state"] != "pending":
            raise ServiceError("conflict", f"Approval {approval_id} is {a['state']}, not pending.")
        if not approve:
            a["state"] = "rejected"
            return dict(a)
        kwargs = dict(a["args"])
        if a["action"] == "start_run":
            kwargs["confirm_gpu_hours"] = confirm_gpu_hours
        try:
            res = await getattr(self, a["action"])(**kwargs)
            a["state"], a["result"] = "done", res.model_dump(mode="json")
        except ServiceError as e:
            a["state"], a["error"] = "failed", {"code": e.code, "message": e.message, "fix": e.fix}
        return dict(a)

    async def wait_approval(self, approval_id, timeout_s=240, progress=None):
        return await self.get_approval(approval_id)

    # ---- the bridge (Amendment 10): a plain in-memory log, no coalescing ----------------------------------
    def _unseen(self) -> dict[str, Any]:
        rows = [a for a in self.activity if a["actor"] == "user" and a["id"] > self.seen]
        return {"unseen": len(rows), "latest_user": rows[-1]["id"] if rows else self.seen,
                "latest_text": rows[-1]["text"] if rows else None}

    async def record_activity(self, actor, kind, text, *, key=None, run_id=None, save_loc=None, path=None, host=None,
                              data=None):
        self.activity.append({"id": len(self.activity) + 1, "at": NOW, "actor": actor, "kind": kind, "text": text,
                              "run_id": run_id, "save_loc": save_loc, "path": path, "host": host,
                              "data": data or {}, "count": 1})
        return {"id": len(self.activity), **self._unseen()}

    async def list_activity(self, limit=200, before=None):
        rows = [a for a in reversed(self.activity) if before is None or a["id"] < before][:limit]
        return ActivityPage(entries=[ActivityEntry.model_validate(a) for a in rows], seen_up_to=self.seen)

    async def set_focus(self, focus):
        self.focus = {**focus, "updated_at": NOW}

    async def studio_context(self, mark_seen=True, limit=30):
        rows = [a for a in self.activity if a["actor"] == "user" and a["id"] > self.seen]
        shown = rows[-limit:]
        if mark_seen and rows:
            self.seen = rows[-1]["id"]
        return StudioContext(studio=True, gui_open=bool(self.focus and self.focus.get("visible")),
                             focus=StudioFocus.model_validate(self.focus) if self.focus else None,
                             activity=[ActivityEntry.model_validate(a) for a in shown], unseen=len(rows),
                             more=len(rows) - len(shown), seen_up_to=self.seen,
                             guide=self.guide if (self.guide.steps or self.guide.done) else None)

    async def get_guide(self):
        return self.guide

    async def set_guide(self, steps, mode="replace"):
        self._record("set_guide", steps=[GuideStepIn.model_validate(x).model_dump() for x in steps], mode=mode)
        new = [GuideStep(id=f"g-{i}", **GuideStepIn.model_validate(x).model_dump()) for i, x in enumerate(steps)]
        self.guide = (GuideState(steps=new) if mode == "replace"
                      else self.guide.model_copy(update={"steps": new + self.guide.steps}))
        return self.guide

    async def pop_guide(self, step_id, how="clicked"):
        g = self.guide
        if g.steps and g.steps[0].id == step_id:
            self.guide = g.model_copy(update={"steps": g.steps[1:], "done": g.done + 1})
        return self.guide

    async def clear_guide(self, by_user=False):
        self.guide = GuideState(done=self.guide.done, stopped=by_user and bool(self.guide.steps))
        return self.guide

    async def show_in_studio(self, run_id=None, save_loc=None, tab=None, note=""):
        self._record("show_in_studio", run_id=run_id, save_loc=save_loc, tab=tab, note=note)
        self.shown.append({"run_id": run_id, "save_loc": save_loc, "tab": tab, "note": note})
        return {"shown": True, "gui_open": bool(self.focus and self.focus.get("visible")), "studio_url": None}

    async def list_runs(self, host=None, states=None, max_age_s=300) -> list[RunSnapshot]:
        self._record("list_runs", host=host, states=states, max_age_s=max_age_s)
        runs = list(self.runs.values())
        if states:
            runs = [r for r in runs if r.state in states]
        return runs

    async def get_run(self, run_id: str, max_age_s: float | None = 60) -> RunSnapshot:
        self._record("get_run", run_id=run_id, max_age_s=max_age_s)
        return self._run(run_id)

    async def sync(self, host=None, run_ids=None) -> list[SyncReport]:
        self._need_hpc("sync", host=host, run_ids=run_ids)
        return [SyncReport(host="casper", as_of=NOW, runs_updated=2, new_runs=0, events=5)]

    async def wait_for_run(self, run_id, until="state_change", timeout_s=300, after=None, progress=None) -> WaitResult:
        self._record("wait_for_run", run_id=run_id, until=until, timeout_s=timeout_s, after=after)
        run = self._run(run_id)
        if progress is not None:
            for i in (1, 2, 3):
                await progress(float(i), 3.0, f"Epoch {33 + i} · waiting for {until}")
        evs = [e for e in self.events if e.run_id == run_id and e.seq > (after or 0)]
        return WaitResult(run_id=run_id, reason="matched", snapshot=run, events=evs,
                          next_after=evs[-1].seq if evs else (after or 0))

    async def get_metrics(self, run_id, source="epoch", columns=None, buckets=1500, t0=None, t1=None,
                          max_age_s=60) -> Metrics:
        self._record("get_metrics", run_id=run_id, source=source, columns=columns, t0=t0, t1=t1)
        self._run(run_id)
        if source == "progress":
            return Metrics(run_id=run_id, source="progress", columns=["loss.mean"],
                           t=[NOW, NOW + timedelta(seconds=5)],
                           fields={"loss.mean": {"min": [0.4, 0.39], "mean": [0.42, 0.41], "max": [0.44, 0.43]}},
                           as_of=NOW)
        cols = ["epoch", "train_loss", "valid_loss", "lr"]
        rows = [[e, 2.0 / (e + 1) + 0.4, 2.1 / (e + 1) + 0.42, 3e-4] for e in range(34)]
        if columns:
            idx = [cols.index(c) for c in columns if c in cols]
            cols = [cols[i] for i in idx]
            rows = [[r[i] for i in idx] for r in rows]
        return Metrics(run_id=run_id, source="epoch", columns=cols, rows=rows, as_of=NOW)

    async def list_outputs(self, run_id: str, max_age_s: float | None = 300) -> Outputs:
        self._record("list_outputs", run_id=run_id, max_age_s=max_age_s)
        run = self._run(run_id)
        return Outputs(run_id=run_id, checkpoints=[OutputFile(path=f"{run.save_loc}/checkpoint.pt", size=10**9)],
                       forecast_dir=None, files=[], as_of=NOW)

    async def get_events(self, run_id=None, after=0, types=None, limit=500) -> EventPage:
        self._record("get_events", run_id=run_id, after=after, types=types, limit=limit)
        evs = [e for e in self.events if e.seq > after and (run_id is None or e.run_id == run_id)
               and (not types or e.type in types)][:limit]
        return EventPage(events=evs, next_after=evs[-1].seq if evs else after)

    async def get_logs(self, run_id, job_key=None, tail_bytes=65536, grep=None) -> Logs:
        self._need_hpc("get_logs", run_id=run_id, job_key=job_key, tail_bytes=tail_bytes, grep=grep)
        self._run(run_id)
        text = "Epoch 34\nloss 0.41\nWARNING lr low\n"
        if grep:
            text = "\n".join(line for line in text.splitlines() if grep in line)
        return Logs(run_id=run_id, job_key="5875448", path="/glade/x/logs/credit.o5875448", text=text,
                    current_frame="34%|███  | 1700/5000", as_of=NOW)

    async def diagnose_run(self, run_id: str) -> Diagnosis:
        self._need_hpc("diagnose_run", run_id=run_id)
        self._run(run_id)
        return Diagnosis(run_id=run_id, summary="Job 3 was killed at walltime during epoch 30.",
                         findings=[Finding(severity="error", where="job 5875447", message="walltime exceeded",
                                           fix="Lower trainer.num_epoch or raise walltime")],
                         exit_status=271, signal="TERM", suggested_next=["resume_run"])

    async def list_files(self, path, pattern="*", host=None) -> Listing:
        self._need_hpc("list_files", path=path, pattern=pattern, host=host)
        prefix = path.rstrip("/") + "/"
        names = sorted({p[len(prefix):].split("/")[0] for p in self.files if p.startswith(prefix)})
        if not names:
            raise ServiceError("not_found", f"{path} does not exist.")
        return Listing(host="casper", path=path,
                       entries=[FileEntry(name=n, type="file" if prefix + n in self.files else "dir", size=10)
                                for n in names])

    async def read_file(self, path, offset=0, length=1048576, host=None) -> dict[str, Any]:
        self._need_hpc("read_file", path=path, offset=offset, length=length, host=host)
        if path not in self.files:
            raise ServiceError("not_found", f"{path} does not exist.")
        text = self.files[path]
        return {"path": path, "size": len(text), "mtime": 1730301127.5, "sha256": _sha(text), "offset": offset,
                "data": text[offset:offset + length], "encoding": "utf-8", "eof": True}

    async def render_fields(self, run_id: str, fields: list[str], **kwargs: Any) -> dict[str, Any]:
        self._need_hpc("render_fields", run_id=run_id, fields=fields, **kwargs)
        self._run(run_id)
        return {"files": [f"/glade/x/plots/{f}.png" for f in fields],
                "images": [{"path": f"/glade/x/plots/{f}.png", "mime": "image/png", "base64": "iVBORw0KGgo="}
                           for f in fields]}

    # ---- live events -------------------------------------------------------------
    async def subscribe(self, run_ids=None, types=None, after=None) -> AsyncIterator[LocalEvent]:
        runs = set(run_ids) if run_ids else None
        tset = set(types) if types else None
        q: asyncio.Queue[LocalEvent] = asyncio.Queue()
        entry = (q, runs, tset)
        self._subscribers.append(entry)
        self.calls.append(("subscribe", {"run_ids": run_ids, "types": types, "after": after}))
        try:
            if after is not None:
                for ev in list(self.events):
                    if ev.seq > after and _match(ev, runs, tset):
                        yield ev
            if not self.live:
                return
            while True:
                yield await q.get()
        finally:
            self._subscribers.remove(entry)


def _match(ev: LocalEvent, runs: set[str] | None, types: set[str] | None) -> bool:
    return (runs is None or ev.run_id in runs) and (types is None or ev.type in types)
