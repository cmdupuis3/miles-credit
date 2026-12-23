"""Laptop-side data shapes shared by core and faces.

Owned by the orchestrator (see CONTRACTS.md). Faces use these models as MCP
output schemas and JSON API bodies, so field names are part of the public
surface: add fields freely, but rename or remove only with a protocol bump.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

RunKind = Literal["preprocess", "train", "rollout", "realtime"]
RunState = Literal["planned", "queued", "running", "completed", "failed", "cancelled", "stopped", "unknown"]
JobStateName = Literal["queued", "held", "running", "finished", "gone", "unknown"]
HealthFlag = Literal["ok", "stalled", "lost", "nan", "diverging", "walltime_risk"]
Severity = Literal["error", "warning", "info"]
ConnectionState = Literal["connected", "needs_login", "unreachable", "local"]


class _Model(BaseModel):
    # NaN/Inf travel as "NaN"/"Infinity"/"-Infinity" (CONTRACTS "Conventions"), so JSON stays valid when a run diverges.
    model_config = ConfigDict(extra="allow", populate_by_name=True, ser_json_inf_nan="strings")


# ---------------------------------------------------------------------------
# Hosts and connections
# ---------------------------------------------------------------------------


class HostInfo(_Model):
    name: str
    transport: Literal["inproc", "ssh", "local"]
    ssh: str | None = None
    python: str
    default: bool = False


class ConnectionStatus(_Model):
    host: str
    state: ConnectionState
    detail: str | None = None
    login_command: str | None = Field(None, description="Command the user can run in a terminal to log in.")
    master_age_s: float | None = None
    remote: dict[str, Any] | None = Field(None, description="The `hello` result, when connected.")


# ---------------------------------------------------------------------------
# Findings and config tools
# ---------------------------------------------------------------------------


class Finding(_Model):
    severity: Severity
    where: str
    message: str
    fix: str | None = None
    config_key: str | None = Field(
        None,
        description="The dotted config key the fix changes, when it points at one, e.g. trainer.train_batch_size "
        "(diagnose_run); the GUI links it to that field.",
    )


class CheckResult(_Model):
    config: str | None
    errors: int
    warnings: int
    findings: list[Finding]
    derived: dict[str, Any] = Field(default_factory=dict)
    ran: Literal["remote", "local"] = "remote"
    cli: str | None = None


class ConfigText(_Model):
    host: str
    path: str
    text: str
    sha256: str


class EditOp(_Model):
    op: Literal["set", "delete", "merge"]
    path: str = Field(description="Dotted config path, e.g. trainer.num_epoch or data.source.ERA5.levels")
    value: Any = None


class EditResult(_Model):
    host: str
    path: str
    diff: str
    written: bool
    sha256: str | None
    check: CheckResult | None = None


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


class PlanJob(_Model):
    index: int
    script: str
    config: str
    depends_on_index: int | None = None


class PlanBudget(_Model):
    """Where a plan stands against the host's GPU-hour budgets (`hello.policy`), worked out when it was planned.

    HPC enforces the budgets at submit; this is so Claude and CREDIT Studio say the same thing before it refuses."""

    per_plan: float | None = Field(None, description="max_gpu_hours_per_plan; null: no per-plan limit.")
    per_day: float | None = Field(None, description="max_gpu_hours_per_day; null: no daily limit.")
    used_24h: float | None = Field(None, description="GPU-hours submitted on the host in the last 24 hours.")
    over_plan: bool = Field(False, description="The estimate is over per_plan: a person must type the GPU-hours.")
    over_day: bool = Field(False, description="used_24h + the estimate is over per_day: HPC will refuse the submit.")


class Plan(_Model):
    plan_id: str
    host: str
    expires_at: datetime
    run_id: str
    run_dir: str
    kind: RunKind
    name: str
    config: str
    config_sha256: str
    save_loc: str
    target: dict[str, Any]
    epochs_total: int | None = None
    epochs_per_job: int | None = None
    jobs: list[PlanJob]
    warnings: list[str] = Field(default_factory=list)
    gpu_hours_estimate: float | None = None
    cli: str
    request: dict[str, Any] = Field(default_factory=dict, description="The remote plan request, incl. run_id.")
    scripts_sha256: list[str] = Field(default_factory=list)
    log_dir: str | None = None
    parent_run_id: str | None = None
    budget: PlanBudget | None = Field(None, description="Null when the host's budget policy is unknown.")


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


class JobView(_Model):
    index: int
    job_id: str
    job_key: str
    state: JobStateName = "unknown"
    raw_state: str | None = None
    exit_status: int | None = None
    signal: str | None = None
    exec_host: str | None = None
    estimated_start: datetime | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    walltime_used: str | None = None
    walltime_limit: str | None = None
    walltime_used_s: float | None = Field(None, description="`walltime_used` in seconds.")
    walltime_limit_s: float | None = Field(None, description="`walltime_limit` in seconds.")
    comment: str | None = None
    end_cause: str | None = Field(
        None,
        description='Why the job ended badly or never ran, e.g. "exit code 1", "walltime exceeded (TERM)", '
        '"killed by signal KILL", "afterok dependency failed", "ended without an exit marker (node failure or kill '
        '-9?)". Null while it is queued, held or running, and when it exited 0 or was cancelled.',
    )
    walltime_exceeded: bool = Field(False, description="The job ended because it ran out of walltime.")


class Progress(_Model):
    epoch: int | None = None
    batch: int | None = None
    batches: int | None = None
    loss: float | None = Field(None, description="Mean over the most recent progress window.")
    loss_epoch: float | None = Field(None, description="Running mean for the current epoch.")
    lr: float | None = None
    grad_norm: float | None = None
    samples_per_s: float | None = None
    eta_epoch_s: float | None = None
    source: Literal["events", "tqdm", "csv"] = "events"
    updated_at: datetime | None = None


class Checkpoint(_Model):
    path: str
    epoch: int | None = None
    kind: str | None = None
    at: datetime | None = None


class RolloutProgress(_Model):
    """The forecasts a rollout has written, from its latest `rollout.progress` event (CONTRACTS "Run state and
    health")."""

    inits_done: int | None = Field(None, description="Forecasts (init times) written so far.")
    inits_total: int | None = Field(None, description="Forecasts the rollout will write.")
    last_init: str | None = Field(None, description="Init time of the last forecast written (ISO, naive UTC).")
    first_init: str | None = Field(None, description="The first planned init time.")
    last_init_planned: str | None = Field(None, description="The last planned init time.")
    steps_per_init: int | None = Field(None, description="Forecast steps (lead times) per init.")
    checkpoint: str | None = Field(None, description="The checkpoint file the model was loaded from.")
    checkpoint_epoch: int | None = Field(
        None,
        description="0-based epoch of that checkpoint: from the event, else from the newest `checkpoint.saved` of "
        "that path on the host before the rollout started.",
    )
    at: datetime | None = Field(None, description="Time of the event.")


class EpochTail(_Model):
    """The last epochs of one loss column, enough for a sparkline (CONTRACTS "Run state and health")."""

    metric: str = Field(description="The training_log.csv column: the one `best` is judged on (valid_loss if any).")
    epochs: list[int | None] = Field(description="The epoch of each value.")
    values: list[float | None] = Field(description="Oldest first; null where the row has no number.")


class CliActions(_Model):
    """Terminal equivalents of the run's actions, shell-quoted; null when the action doesn't apply."""

    resume: str | None = Field(None, description="Resume a train run from its last checkpoint, `chain_left` jobs.")
    cancel: str | None = Field(None, description="Cancel every live (queued, held, running) job: qdel/scancel/kill.")
    cancel_pending: str | None = Field(None, description="Cancel only the live jobs that are not running yet.")
    rollout: str | None = Field(None, description="Submit a rollout with a train run's config.")


class RunSnapshot(_Model):
    run_id: str
    host: str
    name: str
    kind: RunKind
    state: RunState
    detail: str = Field("", description='Human summary, e.g. "Epoch 34 of 100 · job 4 of 10".')
    health: list[HealthFlag] = Field(default_factory=lambda: ["ok"])
    health_notes: list[str] = Field(default_factory=list)
    created: datetime | None = None
    created_by: str | None = None
    config: str | None = None
    save_loc: str | None = None
    run_dir: str | None = None
    target: dict[str, Any] = Field(default_factory=dict)
    epochs_total: int | None = None
    epochs_per_job: int | None = None
    epochs_left: int | None = Field(None, description="epochs_total minus the epochs done (per latest_epoch).")
    chain_left: int | None = Field(None, description="Jobs a resume needs for epochs_left (at least 1).")
    jobs: list[JobView] = Field(default_factory=list)
    progress: Progress | None = None
    latest_epoch: dict[str, Any] | None = Field(None, description="Most recent training_log.csv row.")
    epoch_tail: EpochTail | None = Field(
        None,
        description="The validation loss of the last 50 epochs, for sparklines. Left out of MCP tool results; "
        "get_run_metrics has every row.",
    )
    best: dict[str, Any] | None = Field(None, description="{epoch, metric, value} of the best validation row.")
    last_checkpoint: Checkpoint | None = None
    rollout: RolloutProgress | None = Field(None, description="Rollout and realtime runs: forecasts written so far.")
    stop_reason: str | None = None
    error: dict[str, Any] | None = None
    parent_run_id: str | None = None
    as_of: datetime | None = Field(None, description="Time of the last successful sync of this run.")
    stale: bool = False
    cli: str | None = Field(None, description="Equivalent credit CLI command.")
    cli_actions: CliActions = Field(default_factory=CliActions)


StageKey = Literal["configure", "check", "preprocess", "train", "rollout", "evaluate"]
StageStatus = Literal["done", "active", "wait", "fail", "next", "todo"]


class ExperimentStage(_Model):
    """One step of an experiment's lifecycle, judged from its runs (core/experiments.py)."""

    key: StageKey
    status: StageStatus = Field(description="`next`: the first step not started after the last finished one.")
    why: str = Field(description="What the status was judged from.")


class Experiment(_Model):
    """The runs that share a `save_loc`, and what needs the person there."""

    key: str = Field(description='The `save_loc`, or "run:<run_id>" for a run without one.')
    name: str
    save_loc: str | None
    config: str | None = Field(description="The newest train run's config, else the newest run's.")
    host: str
    run_ids: list[str] = Field(description="Newest first.")
    focus_run_id: str = Field(description="The run the experiment's state is about: the newest live one, else the "
                              "newest.")  # fmt: skip
    train_run_id: str | None = Field(description="The newest train run.")
    attention: list[str] = Field(description="Why it needs the person (failed, stopped, a health flag, approvals "
                                 "waiting); empty when it doesn't.")  # fmt: skip
    approval_ids: list[str] = Field(description="Pending or running approvals that concern it.")
    updated: datetime | None = Field(description="The latest activity known in any of its runs.")
    stale: bool
    stages: list[ExperimentStage]
    editable_config: str | None = Field(description="The config to edit: the experiment's own, not a run's "
                                        "submitted snapshot when there is one.")  # fmt: skip
    editable_config_is_snapshot: bool = Field(description="Only a run snapshot (under .credit/runs/) was found.")


class LocalEvent(_Model):
    seq: int
    run_id: str | None = None
    host: str | None = None
    ts: datetime
    type: str
    src: dict[str, Any] | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class EventPage(_Model):
    events: list[LocalEvent]
    next_after: int = Field(description="Pass as `after` to continue.")


class Metrics(_Model):
    run_id: str
    source: Literal["epoch", "progress"]
    columns: list[str]
    rows: list[list[Any]] = Field(default_factory=list, description="For source=epoch: training_log.csv rows.")
    t: list[datetime] = Field(default_factory=list, description="For source=progress: bucket times.")
    fields: dict[str, dict[str, list[float | None]]] = Field(
        default_factory=dict, description="For source=progress: field -> {min, mean, max}."
    )
    as_of: datetime | None = None
    stale: bool = False


class Logs(_Model):
    run_id: str
    job_key: str | None
    path: str | None
    text: str
    current_frame: str | None = None
    offset: int | None = Field(
        None,
        description="Byte offset in the log file after the last complete line of `text` (a cursor). "
        "`log.appended` events carry the same kind of offset, so a reader can tell which appends it already has.",
    )
    as_of: datetime | None = None
    stale: bool = False


class Diagnosis(_Model):
    run_id: str
    summary: str
    findings: list[Finding]
    exit_status: int | None = None
    signal: str | None = None
    traceback_tail: str | None = None
    log_excerpt: str | None = None
    suggested_next: list[str] = Field(default_factory=list)


class SyncReport(_Model):
    host: str
    as_of: datetime | None
    runs_updated: int
    new_runs: int
    events: int
    errors: list[str] = Field(default_factory=list)


class WaitResult(_Model):
    run_id: str
    reason: Literal["matched", "timeout", "finished"]
    snapshot: RunSnapshot
    events: list[LocalEvent]
    next_after: int


class CancelResult(_Model):
    run_id: str
    cancelled: list[str]
    errors: dict[str, str] = Field(default_factory=dict)
    cli: str | None = Field(None, description="The scheduler command that cancels the same jobs.")


class FileEntry(_Model):
    name: str
    type: Literal["file", "dir"]
    size: int | None = None
    mtime: float | None = None


class Listing(_Model):
    host: str
    path: str
    entries: list[FileEntry]
    truncated: bool = False


class OutputFile(_Model):
    path: str
    size: int | None = None
    mtime: float | None = None


class Outputs(_Model):
    run_id: str
    checkpoints: list[OutputFile] = Field(default_factory=list)
    forecast_dir: str | None = None
    files: list[OutputFile] = Field(default_factory=list)
    truncated: bool = False
    as_of: datetime | None = None
    stale: bool = False


# ---- the bridge between Claude and CREDIT Studio (CONTRACTS "Activity log and focus"; credit-gui DESIGN §5.10) --


class ActivityEntry(_Model):
    """One thing the user or an agent did, from CREDIT Studio's activity log."""

    id: int
    at: datetime
    actor: Literal["user", "agent"] = Field(
        description="Set by the studio from how the request was authenticated: the browser session is the user."
    )
    kind: str = Field(description='e.g. "view", "draft", "approval.decided", "run.started", "config.saved", "tool".')
    text: str = Field(description="One line for people.")
    run_id: str | None = None
    save_loc: str | None = None
    path: str | None = None
    host: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    count: int = Field(1, description="How many times in a row this happened.")


class ActivityPage(_Model):
    entries: list[ActivityEntry] = Field(description="Newest first.")
    seen_up_to: int = Field(0, description="The newest user entry an agent has read (get_studio_context).")


class StudioFocus(_Model):
    """What CREDIT Studio's browser tab shows."""

    route: str = ""
    view: str = Field("", description="all, exp, approvals, activity, new, ...")
    save_loc: str | None = Field(None, description="The experiment open, if any.")
    run_id: str | None = None
    tab: str | None = Field(None, description="setup, training, testing, inference or files.")
    config_path: str | None = None
    draft_ops: list[EditOp] = Field(default_factory=list, description="Unsaved edits to config_path.")
    visible: bool = True
    updated_at: datetime | None = None


# What a guide step can point at in CREDIT Studio's GUI (CONTRACTS "Guides"). The GUI marks these elements with
# `data-guide="<target>"`; its tests check that every fixed target is marked somewhere. `button:launch` is a stage's
# action button (Start training, Resume, Roll out, ...) that opens the launch dialog; `panel:plan` and `button:submit`
# are inside that dialog.
GUIDE_FIXED_TARGETS = (
    "nav:new", "nav:all", "nav:approvals", "nav:activity", "button:sync",
    "panel:loss", "panel:vars", "panel:log", "panel:jobs", "button:resume", "button:cancel",
    "panel:changes", "button:save", "button:discard",
    "button:launch", "panel:plan", "button:submit",
    "panel:rollouts",
)  # fmt: skip
GUIDE_PATTERNS = {
    "experiment": "the experiment in the rail (give save_loc or run_id)",
    "tab:<setup|training|testing|inference|files>": "a tab of the experiment",
    "field:<dotted.path>": "a config field on the Setup tab, e.g. field:trainer.num_epoch",
    "approval:<approval_id>": "an approval card",
    "button:connect:<host>": "a host's Connect button",
}
GUIDE_MAX_STEPS = 12


class GuideStepIn(_Model):
    target: str = Field(description="What to highlight: one of the guide targets, e.g. tab:setup or button:save.")
    note: str = Field("", description="One short line shown with the step.")
    save_loc: str | None = Field(None, description="The experiment the step is in, when it's on an experiment page.")
    run_id: str | None = Field(None, description="Or the run, which names its experiment.")


class GuideStep(GuideStepIn):
    id: str


class GuideState(_Model):
    """Claude's guide: a stack of things for the user to click, the top first. Clicking the top pops it."""

    steps: list[GuideStep] = Field(default_factory=list, description="Top (next to click) first.")
    done: int = Field(0, description="Steps the user clicked or skipped since the guide was set.")
    skipped: int = 0
    stopped: bool = Field(False, description="The user stopped the guide.")


class StudioContext(_Model):
    studio: bool = Field(description="Whether CREDIT Studio is running.")
    gui_open: bool = Field(description="Whether a browser tab showed the studio in the last 75 s.")
    focus: StudioFocus | None = None
    activity: list[ActivityEntry] = Field(
        default_factory=list, description="The user's entries since an agent last looked, oldest first."
    )
    unseen: int = Field(0, description="How many user entries were new before this read.")
    more: int = Field(0, description="Older unseen entries left out of `activity`.")
    seen_up_to: int = 0
    guide: GuideState | None = Field(None, description="Your guide, while one is set or just finished.")


# ---- shapes the studio returns as plain dicts (approvals, login, file reads, `hello`) --------------------------------
# Not validated at runtime: they document the dicts so the GUI's types are generated (credit-gui/src/api/types.gen.ts).
# Keys may be absent, so the generator makes every field with a default optional.


class _Sparse(_Model):
    """A dict the service returns as is: fields with a default may be missing."""


class ApiErrorBody(_Sparse):
    """The `error` of a failed /api call."""

    code: str
    message: str
    fix: str | None = None
    login_command: str | None = None
    data: dict[str, Any] | None = None


class LoginPrompt(_Sparse):
    """One keyboard-interactive prompt (password, Duo)."""

    prompt: str
    echo: bool


class HostKey(_Sparse):
    """The host key to confirm on first connect."""

    fingerprint: str
    type: str


class LoginStep(_Sparse):
    """One step of the in-process SSH login, for the Connect dialog (CONTRACTS "Logging in to an inproc host")."""

    login_id: str | None
    state: Literal["prompt", "confirm_host_key", "connected", "failed"]
    prompts: list[LoginPrompt] | None = None
    instructions: str | None = None
    host_key: HostKey | None = None
    error: str | None = None


class RemoteFile(_Sparse):
    """The remote `read` result (GET /api/file)."""

    path: str
    size: int
    mtime: float
    sha256: str
    offset: int
    data: str
    encoding: Literal["utf-8", "base64"]
    eof: bool


class Budgets(_Sparse):
    """The GPU-hour limits in the host's `remote.yaml`."""

    max_gpu_hours_per_plan: float | None = None
    max_gpu_hours_per_day: float | None = None


class HostPolicy(_Sparse):
    """`hello.policy` (miles-credit credit/remote/__init__.py)."""

    configured: bool | None = None
    files: Any = None
    budgets: Budgets | None = None
    budget_errors: list[Any] | None = None
    used_gpu_hours_24h: float | None = None
    setup_command: str | None = None


class RemoteHello(_Sparse):
    """The parts of the remote `hello` result (`ConnectionStatus.remote`) the GUI reads."""

    credit_version: str | None = None
    python: str | None = None
    host: str | None = None
    user: str | None = None
    system: str | None = None
    allowed_roots: list[str] | None = None
    policy: HostPolicy | None = None


ApprovalAction = Literal[
    "start_run", "cancel_run", "adopt_run", "edit_config", "create_config", "copy_template", "convert_config"
]
ApprovalState = Literal["pending", "running", "done", "failed", "rejected", "expired"]


class ApprovalSummary(_Sparse):
    """What the person sees on an approval card, built by the studio from the plan, files and run."""

    title: str | None = None
    plan: Plan | None = Field(None, description="start_run")
    gpu_hours: float | None = None
    diff: str | None = Field(None, description="edit_config, create_config")
    run_id: str | None = Field(None, description="cancel_run")
    jobs: list[str] | None = Field(None, description="cancel_run: the run's live jobs when the card was built")
    scope: str | None = None
    args: dict[str, Any] | None = Field(None, description="adopt_run")


class Approval(_Sparse):
    """A request that waits for the person in CREDIT Studio's Approvals panel."""

    approval_id: str
    action: ApprovalAction
    host: str
    args: dict[str, Any]
    summary: ApprovalSummary
    state: ApprovalState
    requested_by: str | None
    created_at: float = Field(description="Unix seconds")
    expires_at: float
    decided_at: float | None
    decided_by: str | None
    result: Any
    error: ApiErrorBody | None
    approve_url: str | None = None
