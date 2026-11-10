"""Plans: the remote ``plan`` result held under a ``plan_id`` with a TTL (CONTRACTS "Identifiers"; remote-protocol.md
"plan", "Resuming a run").

``start_run`` re-validates the plan (expired or unknown → ``plan_expired``) and sends
``submit {request, scripts_sha256, config_sha256, created_by}``. Submit is idempotent on HPC (an existing run_dir
returns ``already_submitted``), so a plan is only deleted after a successful submit and a retried start is safe.
"""

from __future__ import annotations

import secrets
import time
from datetime import datetime, timezone
from typing import Any

from ..models import Plan, PlanJob
from ..service_api import ServiceError
from .cache import Cache

DEFAULT_TTL_S = 1800.0


def new_plan_id() -> str:
    return f"plan-{secrets.token_hex(6)}"


class Planner:
    def __init__(self, cache: Cache, ttl_s: float = DEFAULT_TTL_S, time_fn=time.time):
        self.cache = cache
        self.ttl_s = float(ttl_s)
        self.time = time_fn

    def store(self, host: str, remote_plan: dict[str, Any]) -> Plan:
        plan_id = new_plan_id()
        expires = self.time() + self.ttl_s
        self.cache.put_plan(plan_id, host, remote_plan, expires)
        return self.to_model(plan_id, host, remote_plan, expires)

    @staticmethod
    def to_model(plan_id: str, host: str, p: dict[str, Any], expires: float) -> Plan:
        jobs = [
            PlanJob(
                index=int(j.get("index") or i + 1),
                script=str(j.get("script") or ""),
                config=str(j.get("config") or p.get("config") or ""),
                depends_on_index=j.get("depends_on_index"),
            )
            for i, j in enumerate(p.get("jobs") or [])
        ]
        req = p.get("request") or {}
        extra = {k: v for k, v in p.items() if k not in Plan.model_fields and k not in ("jobs",)}
        return Plan(
            plan_id=plan_id,
            host=host,
            expires_at=datetime.fromtimestamp(expires, timezone.utc),
            run_id=str(p.get("run_id") or req.get("run_id") or ""),
            run_dir=str(p.get("run_dir") or ""),
            kind=p.get("kind") or req.get("kind") or "train",
            name=str(p.get("name") or ""),
            config=str(p.get("config") or req.get("config") or ""),
            config_sha256=str(p.get("config_sha256") or ""),
            save_loc=str(p.get("save_loc") or ""),
            target=p.get("target") or {},
            epochs_total=p.get("epochs_total"),
            epochs_per_job=p.get("epochs_per_job"),
            jobs=jobs,
            warnings=[str(w) for w in p.get("warnings") or []],
            gpu_hours_estimate=p.get("gpu_hours_estimate"),
            cli=str(p.get("cli") or ""),
            request=req,
            scripts_sha256=list(p.get("scripts_sha256") or []),
            log_dir=p.get("log_dir"),
            parent_run_id=p.get("parent_run_id") or (req.get("options") or {}).get("resume_from"),
            **extra,
        )

    def load(self, plan_id: str) -> tuple[str, dict[str, Any], Plan]:
        rec = self.cache.get_plan(plan_id)
        if rec is None:
            raise ServiceError(
                "plan_expired",
                f"Unknown plan {plan_id!r}: it expired, was already started, or never existed. Plan again.",
                fix="Call plan_run (or resume_run) again and start the new plan_id.",
            )
        if rec["expires_at"] < self.time():
            raise ServiceError(
                "plan_expired",
                f"Plan {plan_id} expired; the config or queue may have changed since. Plan again.",
                fix="Call plan_run (or resume_run) again and start the new plan_id.",
            )
        return rec["host"], rec["plan"], self.to_model(plan_id, rec["host"], rec["plan"], rec["expires_at"])

    @staticmethod
    def submit_request(remote_plan: dict[str, Any], created_by: str) -> dict[str, Any]:
        req = remote_plan.get("request")
        if not req:
            raise ServiceError("bad_request", "plan has no `request`; the remote credit.remote is too old")
        return {
            "request": req,
            "scripts_sha256": list(remote_plan.get("scripts_sha256") or []),
            "config_sha256": remote_plan.get("config_sha256"),
            "created_by": created_by,
        }

    def consume(self, plan_id: str) -> None:
        self.cache.take_plan(plan_id)
