"""Typed client for the ``credit.remote`` verbs (CONTRACTS §5.4) over a ``Transport``.

Maps ``{"ok": false}`` responses to ``ServiceError(code, …)``, failed SSH auth to ``needs_login`` (with the login
command from §6.2) and network failures to ``unreachable``.
"""

from __future__ import annotations

from typing import Any

from ..service_api import ServiceError
from .transport import Stream, Transport, TransportError

PROTOCOL = 1
LIGHT_TIMEOUT_S = 120.0
HEAVY_TIMEOUT_S = 900.0
HEAVY_VERBS = {"check", "components", "build_config", "docs", "render"}


def transport_error_to_service(e: TransportError, transport: Transport) -> ServiceError:
    host = transport.host
    if e.kind == "needs_login":
        cmd = transport.login_command()
        hint = transport.login_hint()
        if cmd is None and hint:  # inproc (A7.3): no terminal command; the user connects from CREDIT Studio
            return ServiceError(
                "needs_login",
                f"Not logged in to {host}. {hint}, then retry.",
                fix=hint,
                data={"host": host, "login_command": None, "login_hint": hint},
            )
        return ServiceError(
            "needs_login",
            f"Not logged in to {host}. Run this in a terminal, approve the login, then retry: {cmd}",
            fix=cmd,
            data={"host": host, "login_command": cmd},
        )
    if e.kind in ("unreachable", "timeout"):
        return ServiceError("unreachable", e.message, data={"host": host, "kind": e.kind})
    return ServiceError("internal", e.message, data={"host": host, "stderr": e.stderr[-4000:]})


class RemoteClient:
    def __init__(self, transport: Transport):
        self.transport = transport

    @property
    def host(self) -> str:
        return self.transport.host

    async def call(self, verb: str, request: dict[str, Any] | None = None, timeout_s: float | None = None) -> Any:
        if timeout_s is None:
            timeout_s = HEAVY_TIMEOUT_S if verb in HEAVY_VERBS else LIGHT_TIMEOUT_S
        try:
            resp = await self.transport.call(verb, request or {}, timeout_s=timeout_s)
        except TransportError as e:
            raise transport_error_to_service(e, self.transport) from e
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise ServiceError(
                str(err.get("code") or "internal"),
                str(err.get("message") or f"{verb} failed"),
                fix=err.get("fix"),
                data={"host": self.host, "verb": verb,
                      **{k: v for k, v in err.items() if k not in ("code", "message", "fix", "data")},
                      **(err.get("data") if isinstance(err.get("data"), dict) else {})},  # e.g. over_budget's kind
            )
        result = resp.get("result")
        return result if result is not None else {}

    async def follow(self) -> Stream:
        try:
            return await self.transport.open_stream("follow")
        except TransportError as e:
            raise transport_error_to_service(e, self.transport) from e

    # ---- light verbs -----------------------------------------------------
    async def hello(self) -> dict[str, Any]:
        return await self.call("hello", {})

    async def sync(
        self,
        ledger_offset: int,
        runs: dict[str, Any],
        skip_progress_on_backfill: bool = True,
        log_tail_bytes: int = 65536,
        scheduler: bool = True,
    ) -> dict[str, Any]:
        return await self.call(
            "sync",
            {
                "ledger_offset": ledger_offset,
                "runs": runs,
                "skip_progress_on_backfill": skip_progress_on_backfill,
                "log_tail_bytes": log_tail_bytes,
                "scheduler": scheduler,
            },
        )

    async def read(self, path: str, offset: int = 0, length: int = 1048576, encoding: str = "auto") -> dict[str, Any]:
        return await self.call("read", {"path": path, "offset": offset, "length": length, "encoding": encoding})

    async def ls(self, path: str, pattern: str = "*", limit: int = 1000) -> dict[str, Any]:
        return await self.call("ls", {"path": path, "pattern": pattern, "limit": limit})

    async def logs(
        self, run_id: str, job_key: str | None = None, tail_bytes: int = 65536, grep: str | None = None
    ) -> dict[str, Any]:
        return await self.call("logs", {"run_id": run_id, "job_key": job_key, "tail_bytes": tail_bytes, "grep": grep})

    async def write(self, path: str, text: str, if_sha256: str | None) -> dict[str, Any]:
        return await self.call("write", {"path": path, "text": text, "if_sha256": if_sha256})

    async def history(
        self,
        run_id: str,
        fields: list[str],
        buckets: int = 1500,
        t0: str | None = None,
        t1: str | None = None,
    ) -> dict[str, Any]:
        return await self.call("history", {"run_id": run_id, "fields": fields, "buckets": buckets, "t0": t0, "t1": t1})

    async def cancel(self, run_id: str, scope: str = "all") -> dict[str, Any]:
        return await self.call("cancel", {"run_id": run_id, "scope": scope})

    async def plan(
        self, kind: str, config: str, scheduler: str, cluster: str | None, options: dict[str, Any]
    ) -> dict[str, Any]:
        res = await self.call(
            "plan", {"kind": kind, "config": config, "scheduler": scheduler, "cluster": cluster, "options": options}
        )
        return res.get("plan", res)

    async def submit(self, plan: dict[str, Any], created_by: str = "mcp") -> dict[str, Any]:
        return await self.call("submit", {"plan": plan, "created_by": created_by})

    async def adopt(self, **request: Any) -> dict[str, Any]:
        return await self.call("adopt", request)

    # ---- heavy verbs -----------------------------------------------------
    async def check(self, config: str | None = None, yaml: str | None = None, deep: bool = False) -> dict[str, Any]:
        return await self.call("check", {"config": config, "yaml": yaml, "deep": deep})

    async def components(self, kind: str | None = None, key: str | None = None) -> dict[str, Any]:
        return await self.call("components", {"kind": kind, "key": key})

    async def build_config(self, state: dict[str, Any], path: str, write: bool = False) -> dict[str, Any]:
        return await self.call("build_config", {"state": state, "path": path, "write": write})

    async def docs(self, page: str | None = None) -> dict[str, Any]:
        return await self.call("docs", {"page": page})

    async def render(self, **request: Any) -> dict[str, Any]:
        return await self.call("render", request)
