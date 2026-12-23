"""The studio side of the bridge between agents and CREDIT Studio: approvals (S4, DESIGN §10.4), the activity log
and focus (CONTRACTS "Activity log and focus"), and Claude's guide (CONTRACTS "Guides").

``Service`` holds exactly one of these and its public methods (``request_approval``, ``studio_context``,
``set_guide``, ...) delegate to it:

- ``StudioState`` in the studio process. It owns the in-memory state: pending approvals (nothing on disk, where any
  same-user process could write, can create or alter one), the browser tab's focus and the guide. It keeps a
  reference to its ``Service`` for what lives there: the cache (activity log, seen cursor), the event bus, the
  approval summary (planner, files, runs) and the approved action itself.
- ``StudioClient`` in any other process. The same calls over the studio's HTTP API (``delegate.StudioEndpoint``);
  calls only the studio's browser session may make raise here.
"""

from __future__ import annotations

import re
import secrets
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from ..models import (
    GUIDE_FIXED_TARGETS,
    GUIDE_MAX_STEPS,
    ActivityEntry,
    ActivityPage,
    GuideState,
    GuideStep,
    GuideStepIn,
    StudioContext,
    StudioFocus,
)
from ..service_api import APPROVAL_ACTIONS, ServiceError
from .delegate import StudioEndpoint, StudioNotRunning

if TYPE_CHECKING:
    from .service import Service

APPROVAL_TTL_S = 3600.0
GUI_OPEN_S = 75.0  # a visible focus report this recent means the studio is open in a browser
SHOW_TABS = ("setup", "training", "testing", "inference", "files")
# The tabs before the lifecycle tabs, still accepted from older clients and mapped to the new ones.
OLD_TABS = {"monitor": "training", "config": "setup", "launch": "training", "results": "inference"}
SEEN_KEY = "activity.seen"
GUIDE_TARGET = re.compile(r"^(experiment|tab:(" + "|".join(SHOW_TABS) + r")|field:[A-Za-z0-9_.\\\[\]-]{1,200}"
                          r"|approval:appr-[0-9a-f]{6,32}|button:connect:[A-Za-z0-9_.-]{1,64})$")  # fmt: skip
# What each approvable action may be asked with. Never `confirm_gpu_hours`: only the person types that, in the studio.
APPROVAL_ARGS = {
    "start_run": ("plan_id", "created_by"),
    "cancel_run": ("run_id", "scope"),
    "adopt_run": ("save_loc", "config", "kind", "name", "job_ids", "scheduler", "host"),
    "edit_config": ("path", "ops", "write", "if_sha256", "check", "host"),
    "create_config": ("path", "state", "write", "host"),
    "copy_template": ("name", "dest", "check", "host"),
    "convert_config": ("path", "output", "answers", "host"),
}


class StudioState:
    """The bridge state, in the studio process."""

    def __init__(self, svc: Service):
        self.svc = svc
        self.approvals: dict[str, dict[str, Any]] = {}
        self.focus: dict[str, Any] | None = None  # the studio's browser tab, now
        self.focus_at = 0.0
        self.guide = GuideState()

    # ---- approvals ----------------------------------------------------------------------------------------
    async def request_approval(self, action: str, args: dict[str, Any], requested_by: str = "mcp") -> dict[str, Any]:
        svc = self.svc
        if action not in APPROVAL_ACTIONS:
            raise ServiceError("bad_request", f"{action!r} is not an approvable action")
        args = _jsonable(args)
        extra = set(args) - set(APPROVAL_ARGS[action])
        if extra:
            raise ServiceError("bad_request", f"unexpected arguments for {action}: {', '.join(sorted(extra))}")
        for a in self.approvals.values():  # a retried tool call joins the pending approval
            if (a["state"] == "pending" and a["action"] == action and a["args"] == args
                    and time.time() < a["expires_at"]):  # fmt: skip
                return self._view(a)
        h = svc.approval_host(action, args)
        summary = await svc.approval_summary(action, args, h)
        now = time.time()
        expires = now + APPROVAL_TTL_S
        if action == "start_run":
            expires = min(expires, float((svc.cache_().get_plan(args["plan_id"]) or {}).get("expires_at") or expires))
        a = {"approval_id": "appr-" + secrets.token_hex(6), "action": action, "host": h, "args": args,
             "summary": summary, "state": "pending", "requested_by": requested_by, "created_at": now,
             "expires_at": expires, "decided_at": None, "decided_by": None, "result": None, "error": None}  # fmt: skip
        self.approvals = {k: v for k, v in self.approvals.items() if v["created_at"] > now - 86400}
        self.approvals[a["approval_id"]] = a
        svc.engine_().emit(None, h, "approval.requested", {"approval_id": a["approval_id"], "action": action,
                                                            "title": summary.get("title")})  # fmt: skip
        return self._view(a)

    def _view(self, a: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in a.items() if k != "summary"}
        out["summary"] = {k: v for k, v in (a.get("summary") or {}).items() if k != "pin"}
        if out["state"] == "pending" and time.time() >= a["expires_at"]:
            out["state"] = "expired"
        url = self.svc.studio_url
        out["approve_url"] = (url.rstrip("/") + "/#approvals") if url else None
        return out

    async def get_approval(self, approval_id: str) -> dict[str, Any]:
        a = self.approvals.get(approval_id)
        if a is None:
            raise ServiceError("not_found", f"Unknown approval {approval_id!r} (pending approvals end with the studio)")
        return self._view(a)

    async def list_approvals(self, states: list[str] | None = None) -> list[dict[str, Any]]:
        rows = [self._view(a) for a in sorted(self.approvals.values(), key=lambda a: -a["created_at"])]
        return [a for a in rows if not states or a["state"] in states]

    async def decide_approval(self, approval_id: str, approve: bool, confirm_gpu_hours: float | None = None,
                              decided_by: str = "studio") -> dict[str, Any]:  # fmt: skip
        svc = self.svc
        a = self.approvals.get(approval_id)
        if a is None:
            raise ServiceError("not_found", f"Unknown approval {approval_id!r}")
        state = self._view(a)["state"]
        if state != "pending" or a["action"] not in APPROVAL_ACTIONS:
            raise ServiceError("conflict", f"Approval {approval_id} is {state}, not pending.")
        a.update(state="running" if approve else "rejected", decided_at=time.time(), decided_by=decided_by)
        svc.engine_().emit(None, a["host"], "approval.decided", {"approval_id": approval_id, "approved": approve})
        if not approve:
            return self._view(a)
        kwargs = dict(a["args"])
        pin = (a.get("summary") or {}).get("pin") or {}
        if a["action"] == "start_run":
            kwargs["pinned"] = pin
            if confirm_gpu_hours is not None:
                kwargs["confirm_gpu_hours"] = confirm_gpu_hours
        elif a["action"] == "edit_config" and pin.get("if_sha256"):
            kwargs["if_sha256"] = pin["if_sha256"]
        try:
            res = await getattr(svc, a["action"])(**kwargs)
        except ServiceError as e:
            err = {"code": e.code, "message": e.message, "fix": e.fix, "data": _jsonable(e.data)}
            per_plan = e.code == "over_budget" and e.data.get("kind") == "per_plan"
            # Only the per-plan limit takes a typed confirmation; the person can try again with it.
            a.update(state="pending" if per_plan and confirm_gpu_hours is None else "failed", error=err)
        else:
            a.update(state="done", result=_jsonable(res), error=None)
        svc.engine_().emit(None, a["host"], "approval.finished", {"approval_id": approval_id})
        return self._view(a)

    # ---- activity and focus -------------------------------------------------------------------------------
    def _seen(self) -> int:
        return int(self.svc.cache_().kv_get(SEEN_KEY, 0) or 0)

    def _unseen(self) -> dict[str, Any]:
        seen = self._seen()
        rows = self.svc.cache_().activity_after(seen, actor="user")
        last = rows[-1] if rows else None
        return {"unseen": len(rows), "latest_user": last["id"] if last else seen,
                "latest_text": last["text"] if last else None}  # fmt: skip

    async def record_activity(self, actor: Literal["user", "agent"], kind: str, text: str, *, key: str | None = None,
                              run_id: str | None = None, save_loc: str | None = None, path: str | None = None,
                              host: str | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
        refs = {"run_id": run_id, "save_loc": save_loc, "path": path, "host": host}
        seen = self._seen()
        key = key or f"{kind}:{run_id or save_loc or path or host or ''}"
        new_id = self.svc.cache_().add_activity(actor, kind, key, text, refs, _jsonable(data or {}), time.time(),
                                                no_coalesce_upto=seen if actor == "user" else 0)  # fmt: skip
        return {"id": new_id, **self._unseen()}

    async def list_activity(self, limit: int = 200, before: int | None = None) -> ActivityPage:
        rows = self.svc.cache_().activity_page(max(1, min(int(limit), 500)), before)
        return ActivityPage(entries=[_entry(r) for r in rows], seen_up_to=self._seen())

    async def set_focus(self, focus: dict[str, Any]) -> None:
        self.focus = StudioFocus.model_validate({**focus, "updated_at": self.svc.clock()}).model_dump(mode="json")
        self.focus_at = time.time()

    def gui_open(self) -> bool:
        return bool(self.focus and self.focus.get("visible") and time.time() - self.focus_at <= GUI_OPEN_S)

    async def studio_context(self, mark_seen: bool = True, limit: int = 30) -> StudioContext:
        cache = self.svc.cache_()
        seen = self._seen()
        rows = cache.activity_after(seen, actor="user")
        shown = rows[-max(1, int(limit)):] if rows else []
        if mark_seen and rows:
            seen = int(rows[-1]["id"])
            cache.kv_set(SEEN_KEY, seen)
        focus = StudioFocus.model_validate(self.focus) if self.focus else None
        g = self.guide
        return StudioContext(studio=True, gui_open=self.gui_open(), focus=focus, activity=[_entry(r) for r in shown],
                             unseen=len(rows), more=len(rows) - len(shown), seen_up_to=seen,
                             guide=g if (g.steps or g.done or g.stopped) else None)  # fmt: skip

    async def show_in_studio(self, run_id: str | None = None, save_loc: str | None = None, tab: str | None = None,
                             note: str = "") -> dict[str, Any]:
        if not run_id and not save_loc:
            raise ServiceError("bad_request", "Say what to show: a run_id or a save_loc.")
        tab = OLD_TABS.get(tab, tab) if tab is not None else None
        if tab is not None and tab not in SHOW_TABS:
            raise ServiceError("bad_request", f"tab must be one of {', '.join(SHOW_TABS)}")
        host = None
        if run_id:
            row = self.svc.cache_().run_row(run_id)
            if row is None:
                raise ServiceError("unknown_run", f"Unknown run {run_id!r}.", fix="list_runs shows the runs.")
            host = row["host"]
            save_loc = save_loc or ((row.get("snapshot") or {}).get("save_loc"))
        note = " ".join(str(note or "").split())[:500]
        self.svc.engine_().emit(None, host, "studio.show", {"run_id": run_id, "save_loc": save_loc, "tab": tab,
                                                            "note": note})  # fmt: skip
        return {"shown": True, "gui_open": self.gui_open(), "studio_url": self.svc.studio_url}

    # ---- Claude's guide -----------------------------------------------------------------------------------
    def _guide_changed(self) -> GuideState:
        self.svc.engine_().emit(None, None, "studio.guide", self.guide.model_dump(mode="json"))
        return self.guide

    async def get_guide(self) -> GuideState:
        return self.guide

    def _guide_step(self, s: GuideStepIn) -> GuideStep:
        t = s.target.strip()
        if t.startswith("tab:") and t[4:] in OLD_TABS:
            t = "tab:" + OLD_TABS[t[4:]]
        if t not in GUIDE_FIXED_TARGETS and not GUIDE_TARGET.match(t):
            raise ServiceError("bad_request", f"Unknown guide target {t!r}.",
                               fix="Use one of the targets listed in guide_user's description.")  # fmt: skip
        save_loc = s.save_loc
        if s.run_id:
            row = self.svc.cache_().run_row(s.run_id)
            if row is None:
                raise ServiceError("unknown_run", f"Unknown run {s.run_id!r}.", fix="list_runs shows the runs.")
            save_loc = save_loc or (row.get("snapshot") or {}).get("save_loc")
        if t == "experiment" and not (save_loc or s.run_id):
            raise ServiceError("bad_request", "An `experiment` step needs a save_loc or a run_id.")
        return GuideStep(id="g-" + secrets.token_hex(4), target=t, note=" ".join(s.note.split())[:200],
                         save_loc=save_loc, run_id=s.run_id)  # fmt: skip

    async def set_guide(self, steps: list[GuideStepIn], mode: Literal["replace", "push"] = "replace") -> GuideState:
        new = [self._guide_step(x) for x in steps]
        if mode == "push":
            stack = new + self.guide.steps
            if len(stack) > GUIDE_MAX_STEPS:
                raise ServiceError("bad_request", f"A guide holds at most {GUIDE_MAX_STEPS} steps.")
            self.guide = self.guide.model_copy(update={"steps": stack, "stopped": False})
        else:
            if len(new) > GUIDE_MAX_STEPS:
                raise ServiceError("bad_request", f"A guide holds at most {GUIDE_MAX_STEPS} steps.")
            self.guide = GuideState(steps=new)
        return self._guide_changed()

    async def pop_guide(self, step_id: str, how: Literal["clicked", "skipped"] = "clicked") -> GuideState:
        g = self.guide
        if not g.steps or g.steps[0].id != step_id:
            return g  # a second click, or a step Claude already replaced
        self.guide = g.model_copy(update={"steps": g.steps[1:], "done": g.done + 1,
                                          "skipped": g.skipped + (how == "skipped")})  # fmt: skip
        return self._guide_changed()

    async def clear_guide(self, by_user: bool = False) -> GuideState:
        self.guide = GuideState(done=self.guide.done, skipped=self.guide.skipped,
                                stopped=by_user and bool(self.guide.steps))  # fmt: skip
        return self._guide_changed()


class StudioClient:
    """The same calls as ``StudioState``, from a process that isn't the studio: over the studio's HTTP API."""

    def __init__(self, endpoint: StudioEndpoint):
        self.endpoint = endpoint

    async def _api(self, method: str, path: str, body: dict[str, Any] | None = None, timeout_s: float = 60) -> Any:
        """Call the running CREDIT Studio with the bearer token; its errors come back as ``ServiceError``."""
        try:
            resp = await self.endpoint.request(method, path, json=body, timeout_s=timeout_s)
        except StudioNotRunning:
            fix = "Ask the user to start it (run: credit-studio), open its link, then try again."
            raise ServiceError("needs_studio", "Approvals happen in CREDIT Studio, which isn't running.", fix=fix) from None
        except Exception as e:
            raise ServiceError("needs_studio", f"CREDIT Studio did not answer ({type(e).__name__}).",
                               fix="Check that credit-studio is running.") from None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code == 200:
            return data
        err = (data or {}).get("error") if isinstance(data, dict) else None
        err = err if isinstance(err, dict) else {}
        raise ServiceError(str(err.get("code") or "internal"), str(err.get("message") or f"HTTP {resp.status_code}"),
                           fix=err.get("fix"), data=err.get("data") or {})  # fmt: skip

    # ---- approvals ----------------------------------------------------------------------------------------
    async def request_approval(self, action: str, args: dict[str, Any], requested_by: str = "mcp") -> dict[str, Any]:
        return await self._api("POST", "/api/approvals", {"action": action, "args": args, "requested_by": requested_by})

    async def get_approval(self, approval_id: str) -> dict[str, Any]:
        return await self._api("GET", f"/api/approvals/{approval_id}")

    async def list_approvals(self, states: list[str] | None = None) -> list[dict[str, Any]]:
        return await self._api("GET", "/api/approvals" + (f"?states={','.join(states)}" if states else ""))

    async def decide_approval(self, approval_id: str, approve: bool, confirm_gpu_hours: float | None = None,
                              decided_by: str = "studio") -> dict[str, Any]:  # fmt: skip
        raise ServiceError("approval_required", "Only CREDIT Studio's browser tab can approve.")

    # ---- activity and focus -------------------------------------------------------------------------------
    async def record_activity(self, actor: Literal["user", "agent"], kind: str, text: str, *, key: str | None = None,
                              run_id: str | None = None, save_loc: str | None = None, path: str | None = None,
                              host: str | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Never raises: without a studio there is nobody to tell."""
        body = {"kind": kind, "text": text, "key": key, "data": data or {}, "run_id": run_id, "save_loc": save_loc,
                "path": path, "host": host}  # fmt: skip
        try:  # the studio decides the actor from our token: always "agent"
            return dict(await self._api("POST", "/api/activity", body, timeout_s=3))
        except ServiceError:
            return {"id": None, "unseen": 0, "latest_user": 0, "latest_text": None}

    async def list_activity(self, limit: int = 200, before: int | None = None) -> ActivityPage:
        q = f"?limit={int(limit)}" + (f"&before={int(before)}" if before is not None else "")
        return ActivityPage.model_validate(await self._api("GET", "/api/activity" + q))

    async def set_focus(self, focus: dict[str, Any]) -> None:
        raise ServiceError("unsupported", "Only CREDIT Studio's browser tab reports what it shows.")

    async def studio_context(self, mark_seen: bool = True, limit: int = 30) -> StudioContext:
        try:
            q = f"?mark_seen={'1' if mark_seen else '0'}&limit={int(limit)}"
            return StudioContext.model_validate(await self._api("GET", "/api/studio/context" + q))
        except ServiceError as e:
            if e.code != "needs_studio":
                raise
            return StudioContext(studio=False, gui_open=False)

    async def show_in_studio(self, run_id: str | None = None, save_loc: str | None = None, tab: str | None = None,
                             note: str = "") -> dict[str, Any]:
        body = {"run_id": run_id, "save_loc": save_loc, "tab": tab, "note": note}
        return dict(await self._api("POST", "/api/studio/show", body, timeout_s=10))

    # ---- Claude's guide -----------------------------------------------------------------------------------
    async def get_guide(self) -> GuideState:
        return GuideState.model_validate(await self._api("GET", "/api/studio/guide"))

    async def set_guide(self, steps: list[GuideStepIn], mode: Literal["replace", "push"] = "replace") -> GuideState:
        body = {"steps": [x.model_dump(mode="json") for x in steps], "mode": mode}
        return GuideState.model_validate(await self._api("PUT", "/api/studio/guide", body))

    async def pop_guide(self, step_id: str, how: Literal["clicked", "skipped"] = "clicked") -> GuideState:
        raise ServiceError("unsupported", "Only CREDIT Studio's browser tab follows a guide.")

    async def clear_guide(self, by_user: bool = False) -> GuideState:
        return GuideState.model_validate(await self._api("DELETE", "/api/studio/guide"))


def _entry(row: dict[str, Any]) -> ActivityEntry:
    return ActivityEntry.model_validate({**row, "at": datetime.fromtimestamp(row["at"], tz=timezone.utc)})


def _jsonable(obj: Any) -> Any:
    """Pydantic models and plain containers, as JSON-ready data (for the approvals table)."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj
