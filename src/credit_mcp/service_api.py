"""Types shared by core's `credit_mcp.core.service.Service` and the faces: `ServiceError` and a few aliases.

The faces code against `Service` itself; this module stays dependency-free so core modules (planner, sync,
remote, ...) and faces can import the error type without importing the service.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal, get_args

from .models import ApprovalAction

ProgressCallback = Callable[[float, float | None, str | None], Awaitable[None]]
"""(progress, total, message) — faces forward it as MCP notifications/progress."""

WaitUntil = Literal["state_change", "epoch", "checkpoint", "finished", "any"]

APPROVAL_ACTIONS: tuple[str, ...] = get_args(ApprovalAction)
"""Actions a person must approve (DESIGN §10.4, S4): in CREDIT Studio for an `inproc` host, else in-chat."""


class ServiceError(Exception):
    """A failure the faces should show to the user/model as-is.

    `code` is one of the credit.remote error codes (remote-protocol.md "Error codes") or a
    laptop-side code: needs_login, unreachable, plan_expired, unknown_host,
    unknown_run.
    """

    def __init__(self, code: str, message: str, fix: str | None = None, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix
        self.data = data or {}
