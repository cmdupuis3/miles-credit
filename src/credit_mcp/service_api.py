"""The interface faces code against. Core's `credit_mcp.core.service.Service` implements it.

Owned by the orchestrator (see CONTRACTS.md). Every method that reflects HPC
state honours `max_age_s`: serve from the cache when it is fresh enough,
otherwise sync first; if the host is unreachable, return the cached value
with `stale=True` rather than raising. Methods that must reach HPC to act
(plan, start, cancel, write) raise `ServiceError` with code `needs_login`
or `unreachable` instead.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal, Protocol, runtime_checkable

from .models import (
    ActivityPage,
    GuideState,
    GuideStepIn,
    CancelResult,
    CheckResult,
    ConfigText,
    ConnectionStatus,
    Diagnosis,
    EditOp,
    EditResult,
    EventPage,
    HostInfo,
    LocalEvent,
    Listing,
    Logs,
    Metrics,
    Outputs,
    Plan,
    RunKind,
    RunSnapshot,
    StudioContext,
    SyncReport,
    WaitResult,
)

ProgressCallback = Callable[[float, float | None, str | None], Awaitable[None]]
"""(progress, total, message) — faces forward it as MCP notifications/progress."""

WaitUntil = Literal["state_change", "epoch", "checkpoint", "finished", "any"]

APPROVAL_ACTIONS = ("start_run", "cancel_run", "adopt_run", "edit_config", "create_config", "copy_template",
                    "convert_config")  # fmt: skip
"""Actions a person must approve (DESIGN §10.4, S4): in CREDIT Studio for an `inproc` host, else in-chat."""


class ServiceError(Exception):
    """A failure the faces should show to the user/model as-is.

    `code` is one of the credit.remote error codes (CONTRACTS.md §5.1) or a
    laptop-side code: needs_login, unreachable, plan_expired, unknown_host,
    unknown_run.
    """

    def __init__(self, code: str, message: str, fix: str | None = None, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix
        self.data = data or {}


@runtime_checkable
class ServiceAPI(Protocol):
    # ---- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        """Open the cache and start background work (follow channels, queued-run syncs)."""

    async def stop(self) -> None:
        """Stop background work and close follow channels and the cache."""

    # ---- hosts and session ----------------------------------------------
    def hosts(self) -> list[HostInfo]: ...

    def default_host(self) -> str: ...

    async def connection_status(self, host: str | None = None) -> list[ConnectionStatus]: ...

    async def describe_system(self, host: str | None = None) -> dict[str, Any]:
        """The remote `hello` result plus the host profile (never secrets)."""

    # ---- in-process SSH login and delegation (CONTRACTS A7; studio only, never MCP tools) ----
    async def begin_login(self, host: str) -> dict[str, Any]:
        """Start logging in to an `inproc` host: {login_id, state, prompts, instructions, host_key} (A7.2)."""

    async def continue_login(
        self, host: str, login_id: str, responses: list[str] | None = None, trust_host_key: bool = False
    ) -> dict[str, Any]:
        """Answer the prompts of a login, or confirm a first-seen host key (A7.2)."""

    async def logout(self, host: str) -> None:
        """Close the in-process SSH session of `host`."""

    async def remote_call(
        self, host: str, verb: str, request: dict[str, Any] | None = None, timeout_s: float | None = None
    ) -> dict[str, Any]:
        """Run one credit.remote verb over this process's session; returns the remote response object (A7.3)."""

    # ---- learn -----------------------------------------------------------
    async def list_components(self, host: str | None = None, kind: str | None = None) -> dict[str, Any]: ...

    async def describe_component(self, kind: str, key: str, host: str | None = None) -> dict[str, Any]: ...

    async def list_docs(self, host: str | None = None) -> list[str]: ...

    async def read_doc(self, page: str, host: str | None = None) -> str: ...

    # ---- configs ---------------------------------------------------------
    async def check_config(
        self, path: str | None = None, yaml_text: str | None = None, deep: bool = False, host: str | None = None
    ) -> CheckResult: ...

    async def read_config(self, path: str, host: str | None = None) -> ConfigText: ...

    async def edit_config(
        self,
        path: str,
        ops: list[EditOp],
        write: bool = True,
        if_sha256: str | None = None,
        check: bool = True,
        host: str | None = None,
    ) -> EditResult:
        """Apply ops with comment-preserving YAML round-tripping; write via the remote `write` verb."""

    async def write_config(
        self, path: str, text: str, if_sha256: str | None = None, check: bool = True, host: str | None = None
    ) -> EditResult: ...

    async def create_config(
        self, path: str, state: dict[str, Any], write: bool = True, host: str | None = None
    ) -> EditResult:
        """Non-interactive `credit begin`: remote `build_config`, then (optionally) write and check."""

    async def list_examples(self, host: str | None = None) -> list[str]:
        """Example configs shipped with CREDIT (remote `examples`)."""

    async def read_example(self, name: str, host: str | None = None) -> str:
        """Text of one example config (remote `examples {name}`)."""

    async def copy_template(self, name: str, dest: str, check: bool = True, host: str | None = None) -> EditResult:
        """Copy an example config to `dest` (must not exist), then optionally check it (`credit init`)."""

    async def convert_config(
        self, path: str, output: str | None = None, answers: dict[str, Any] | None = None, host: str | None = None
    ) -> EditResult:
        """gen1 -> gen2 conversion (remote `convert`); may raise unsupported."""

    # ---- runs ------------------------------------------------------------
    async def plan_run(
        self,
        kind: RunKind,
        config: str,
        scheduler: Literal["pbs", "slurm", "local"] = "pbs",
        cluster: str | None = None,
        options: dict[str, Any] | None = None,
        host: str | None = None,
    ) -> Plan: ...

    async def start_run(self, plan_id: str, created_by: str = "mcp", confirm_gpu_hours: float | None = None,
                        pinned: dict[str, Any] | None = None) -> RunSnapshot:
        """Submit a plan. ``confirm_gpu_hours`` is set only from a person's typed confirmation in the studio;
        ``pinned`` (request and hashes as shown for approval) makes the submit refuse a plan that changed since."""

    async def resume_run(self, run_id: str, options: dict[str, Any] | None = None) -> Plan:
        """Plan a new run continuing a train run (`resume_from`, CONTRACTS A1.7); goes through start_run."""

    async def cancel_run(self, run_id: str, scope: Literal["all", "pending"] = "all") -> CancelResult: ...

    async def adopt_run(
        self,
        save_loc: str,
        config: str | None = None,
        kind: RunKind = "train",
        name: str | None = None,
        job_ids: list[str] | None = None,
        scheduler: Literal["pbs", "slurm", "local"] = "pbs",
        host: str | None = None,
    ) -> RunSnapshot: ...

    # ---- approvals (S4) ----------------------------------------------------
    def approval_host(self, action: str, args: dict[str, Any]) -> str:
        """The host an approvable action would act on."""

    def host_transport(self, host: str) -> str:
        """``inproc`` | ``ssh`` | ``local``."""

    async def request_approval(self, action: str, args: dict[str, Any], requested_by: str = "mcp") -> dict[str, Any]:
        """Queue an action for approval in CREDIT Studio. Returns ``{approval_id, action, host, args, summary,
        state: pending, created_at, expires_at, ...}``."""

    async def get_approval(self, approval_id: str) -> dict[str, Any]:
        """``state``: pending | running | done | failed | rejected | expired; ``result`` / ``error`` when finished.
        Approvals live in the studio's memory; other processes ask it over HTTP."""

    async def list_approvals(self, states: list[str] | None = None) -> list[dict[str, Any]]: ...

    async def decide_approval(self, approval_id: str, approve: bool, confirm_gpu_hours: float | None = None,
                              decided_by: str = "studio") -> dict[str, Any]:
        """Approve (and run the action) or reject. Only the studio's browser session calls this."""

    async def wait_approval(self, approval_id: str, timeout_s: float = 240,
                            progress: ProgressCallback | None = None) -> dict[str, Any]: ...

    # ---- the bridge between agents and CREDIT Studio (Amendment 10) -------------------------------------
    async def record_activity(self, actor: Literal["user", "agent"], kind: str, text: str, *, key: str | None = None,
                              run_id: str | None = None, save_loc: str | None = None, path: str | None = None,
                              host: str | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Add to the studio's activity log. Returns ``{id, unseen, latest_user, latest_text}``: the user entries an
        agent hasn't read. Outside the studio it asks the studio over HTTP (as an agent) and never raises."""

    async def list_activity(self, limit: int = 200, before: int | None = None) -> ActivityPage: ...

    async def set_focus(self, focus: dict[str, Any]) -> None:
        """What the studio's browser tab shows now. Only the studio's browser session calls this."""

    async def studio_context(self, mark_seen: bool = True, limit: int = 30) -> StudioContext:
        """The focus and the user's entries since an agent last looked; ``mark_seen`` moves the seen cursor."""

    async def show_in_studio(self, run_id: str | None = None, save_loc: str | None = None, tab: str | None = None,
                             note: str = "") -> dict[str, Any]:
        """Ask the GUI to show a banner pointing at a run or experiment. Returns ``{shown, gui_open}``."""

    async def get_guide(self) -> GuideState: ...

    async def set_guide(self, steps: list[GuideStepIn], mode: Literal["replace", "push"] = "replace") -> GuideState:
        """Claude's guide: a stack of GUI elements for the user to click, the top first. ``push`` puts the new steps
        on top of the current ones (a detour); ``replace`` starts over. No steps clears it."""

    async def pop_guide(self, step_id: str, how: Literal["clicked", "skipped"] = "clicked") -> GuideState:
        """The user clicked (or skipped) the top step. A stale id (not the top) changes nothing. Studio session only."""

    async def clear_guide(self, by_user: bool = False) -> GuideState: ...

    async def list_runs(
        self, host: str | None = None, states: list[str] | None = None, max_age_s: float | None = 300
    ) -> list[RunSnapshot]: ...

    async def get_run(self, run_id: str, max_age_s: float | None = 60) -> RunSnapshot: ...

    async def sync(self, host: str | None = None, run_ids: list[str] | None = None) -> list[SyncReport]: ...

    async def wait_for_run(
        self,
        run_id: str,
        until: WaitUntil = "state_change",
        timeout_s: float = 300,
        after: int | None = None,
        progress: ProgressCallback | None = None,
    ) -> WaitResult: ...

    async def get_metrics(
        self,
        run_id: str,
        source: Literal["epoch", "progress"] = "epoch",
        columns: list[str] | None = None,
        buckets: int = 1500,
        t0: str | None = None,
        t1: str | None = None,
        max_age_s: float | None = 60,
    ) -> Metrics:
        """source=epoch: training_log.csv rows. source=progress: remote `history` (columns -> fields),
        merged with cached progress events newer than its last bucket; cached-only and stale when offline."""

    async def list_outputs(self, run_id: str, max_age_s: float | None = 300) -> Outputs:
        """Checkpoints and forecast files (remote `outputs`)."""

    async def get_events(
        self, run_id: str | None = None, after: int = 0, types: list[str] | None = None, limit: int = 500
    ) -> EventPage:
        """Events from the local cache (no HPC round trip)."""

    async def get_logs(
        self, run_id: str, job_key: str | None = None, tail_bytes: int = 65536, grep: str | None = None
    ) -> Logs: ...

    async def diagnose_run(self, run_id: str) -> Diagnosis: ...

    async def list_files(self, path: str, pattern: str = "*", host: str | None = None) -> Listing: ...

    async def read_file(
        self, path: str, offset: int = 0, length: int = 1048576, host: str | None = None
    ) -> dict[str, Any]:
        """The remote `read` result (scoped by credit.remote's allowed roots)."""

    async def render_fields(self, run_id: str, fields: list[str], **kwargs: Any) -> dict[str, Any]:
        """Remote `render`; returns {files: [...], images: [{path, mime, base64}]}. May raise unsupported."""

    # ---- live events -----------------------------------------------------
    def subscribe(
        self, run_ids: list[str] | None = None, types: list[str] | None = None, after: int | None = None
    ) -> AsyncIterator[LocalEvent]:
        """Replay cached events with seq > after (when given), then yield new ones as they arrive.

        Opening a subscription for a running run makes sure its follow channel is open; the
        channel closes when no subscriber or open-app consumer needs it.
        """
