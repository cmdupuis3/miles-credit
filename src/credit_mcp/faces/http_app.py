"""The local HTTP face for `credit-studio`: MCP over streamable HTTP, a JSON API, SSE, and a placeholder page.

Routes:
- `/mcp`        streamable HTTP MCP, from the same `build_server`
- `/api/*`      JSON endpoints mirroring `ServiceAPI` (bodies and responses are the shared pydantic models)
- `/events`     SSE of `LocalEvent` JSON (`id: <seq>`), `Last-Event-ID` replay, `?runs=a,b&types=x,y&after=N`
- `/healthz`    liveness, no auth
- `/login?t=`   redeems a one-time login code (never the token), sets the `credit_studio` cookie, and moves on to
                `/` from a page of its own (a same-site navigation, so the SameSite=Strict cookie is sent)
- `/api/login-link`: POST, session only: a one-time login URL for another browser
- `/`           the CREDIT Studio GUI (`static/gui/`, built from cmd/credit-gui) with a strict CSP; without a build,
                a minimal run list and the Connect dialog for `inproc` hosts
- `/assets/*`   the GUI's scripts, styles and fonts (same auth as everything else)
- `/api/hosts/{host}/login[/{login_id}]`, `/api/hosts/{host}/logout`: the in-process SSH login (CONTRACTS A7.2)
- `/api/remote/{host}`: one credit.remote verb over the studio's session, for other credit-mcp processes (A7.3)

While serving, the app lifespan writes `$CREDIT_MCP_HOME/studio.json` (0600) so stdio `credit-mcp` processes can
find the studio, and removes it on shutdown.

Security (CONTRACTS A1.17): binds 127.0.0.1 by default; every request must carry a loopback `Host` with the
served port; non-GET requests with a foreign `Origin` are refused; everything except `/healthz` and `/login`
needs `Authorization: Bearer <token>` or the `credit_studio` cookie. The token is compared with
`hmac.compare_digest` and never logged or echoed.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Literal

import anyio
import anyio.abc
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field, ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from credit_mcp.core.delegate import remove_studio_info, write_studio_info
from credit_mcp.models import GUIDE_MAX_STEPS, EditOp, GuideStepIn, RunKind
from credit_mcp.service_api import ServiceAPI, ServiceError

from .mcp_server import build_server

logger = logging.getLogger(__name__)

COOKIE = "credit_studio"
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
_STATUS = {
    "bad_request": 400, "forbidden_path": 403, "not_found": 404, "unknown_run": 404, "unknown_host": 404,
    "conflict": 409, "plan_expired": 410, "config_error": 422, "needs_dependency": 424, "unsupported": 501,
    "needs_login": 503, "unreachable": 503, "scheduler_error": 502, "internal": 500,
    "approval_required": 403, "over_budget": 403,
}
# credit.remote verbs that change something on HPC: never run for a bearer client through /api/remote (S4). They
# go through an approval a person gives in the studio's browser tab.
MUTATING_VERBS = {"submit", "cancel", "write", "adopt"}

# The GUI, prebuilt by `npm run build` in cmd/credit-gui (credit-gui DESIGN §8). Absent in a checkout that never built
# it; `/` then serves the placeholder page below.
GUI_DIR = Path(__file__).parent / "static" / "gui"
# credit-gui DESIGN §6: no inline scripts and nothing from other origins. Inline style *attributes* stay blocked too;
# the GUI sets styles through the CSSOM, which style-src doesn't govern.
GUI_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; font-src 'self'; "
           "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
GUI_HEADERS = {"Content-Security-Policy": GUI_CSP, "X-Content-Type-Options": "nosniff",
               "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache"}
# After /login: a page that moves on to `/` itself. A 303 would make `/` part of the navigation that opened the link,
# and when that came from another site (a chat's web view) the SameSite=Strict cookie isn't sent on it, so the first
# page says "not logged in" until a reload. The page's own navigation is same-site. No script: CSP default-src 'none'.
LOGGED_IN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="0;url=/"><meta name="color-scheme" content="light dark">
<title>CREDIT Studio</title></head><body><p>Logged in. <a href="/">Open CREDIT Studio</a></p></body></html>"""
LOGGED_IN_HEADERS = {"Content-Security-Policy": "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
                     "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
NOT_LOGGED_IN = ("Not logged in to CREDIT Studio. Open the one-time link credit-studio printed in its terminal, or "
                 "press Enter there for a new one.")


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class _Body(BaseModel):
    host: str | None = None


class ApprovalRequest(BaseModel):
    action: str
    args: dict[str, Any] = {}
    requested_by: str | None = None


class DecideRequest(BaseModel):
    confirm_gpu_hours: float | None = None  # typed by the person, for a plan over the per-plan budget


class StartRequest(BaseModel):
    confirm_gpu_hours: float | None = None  # typed by the person, for a plan over the per-plan budget


class PlanRequest(_Body):
    kind: RunKind
    config: str
    scheduler: Literal["pbs", "slurm", "local"] = "pbs"
    cluster: str | None = None
    options: dict[str, Any] | None = None


class CancelRequest(BaseModel):
    scope: Literal["all", "pending"] = "all"


class ResumeRequest(BaseModel):
    options: dict[str, Any] | None = None


class SyncRequest(_Body):
    run_ids: list[str] | None = None


class AdoptRequest(_Body):
    save_loc: str
    config: str | None = None
    kind: RunKind = "train"
    name: str | None = None
    job_ids: list[str] | None = None
    scheduler: Literal["pbs", "slurm", "local"] = "pbs"


class CheckRequest(_Body):
    path: str | None = None
    yaml_text: str | None = None
    deep: bool = False


class EditRequest(_Body):
    path: str
    ops: list[EditOp]
    write: bool = True
    if_sha256: str | None = None
    check: bool = True


class WriteRequest(_Body):
    path: str
    text: str
    if_sha256: str | None = None
    check: bool = True


class CreateConfigRequest(_Body):
    path: str
    state: dict[str, Any]
    write: bool = True


class CopyTemplateRequest(_Body):
    name: str
    dest: str
    check: bool = True


class ConvertRequest(_Body):
    path: str
    output: str | None = None
    answers: dict[str, Any] | None = None


class RemoteRequest(BaseModel):
    verb: str
    request: dict[str, Any] | None = None
    timeout_s: float | None = None


class RenderRequest(BaseModel):
    fields: list[str]
    level: int = 0
    checkpoint: str | None = None
    sample_date: str | None = None
    denorm: bool = True


class ActivityRequest(BaseModel):
    """An activity entry. The actor comes from the authentication, not the body (Amendment 10)."""

    kind: str = Field(max_length=40)
    text: str = Field(max_length=300)
    key: str | None = Field(None, max_length=600)
    run_id: str | None = Field(None, max_length=200)
    save_loc: str | None = Field(None, max_length=1000)
    path: str | None = Field(None, max_length=1000)
    host: str | None = Field(None, max_length=100)
    data: dict[str, Any] = Field(default_factory=dict)


class FocusRequest(BaseModel):
    route: str = Field("", max_length=2000)
    view: str = Field("", max_length=40)
    save_loc: str | None = Field(None, max_length=1000)
    run_id: str | None = Field(None, max_length=200)
    tab: str | None = Field(None, max_length=40)
    config_path: str | None = Field(None, max_length=1000)
    draft_ops: list[EditOp] = Field(default_factory=list, max_length=200)
    visible: bool = True


class ShowRequest(BaseModel):
    run_id: str | None = None
    save_loc: str | None = None
    tab: str | None = None
    note: str = Field("", max_length=500)


class GuideRequest(BaseModel):
    steps: list[GuideStepIn] = Field(default_factory=list, max_length=GUIDE_MAX_STEPS)
    mode: Literal["replace", "push"] = "replace"


class GuidePopRequest(BaseModel):
    id: str = Field(max_length=40)
    how: Literal["clicked", "skipped"] = "clicked"


# What the browser session may report that only the GUI knows; the studio records the rest itself.
GUI_ACTIVITY_KINDS = frozenset({"view", "draft", "draft.discarded", "log.search", "cli.copied", "prompt.copied"})
AGENT_ACTIVITY_KINDS = frozenset({"tool"})
MAX_ACTIVITY_DATA = 8192


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dump(obj: Any) -> Any:
    """JSON-ready data. Models serialize NaN/Inf as strings (A1.15); other floats are sanitized the same way."""
    if isinstance(obj, BaseModel):
        return json.loads(obj.model_dump_json())
    if isinstance(obj, list):
        return [_dump(o) for o in obj]
    if isinstance(obj, dict):
        return {k: _dump(v) for k, v in obj.items()}
    if isinstance(obj, float) and obj != obj:
        return "NaN"
    if isinstance(obj, float) and obj in (float("inf"), float("-inf")):
        return "Infinity" if obj > 0 else "-Infinity"
    return obj


def _ok(obj: Any) -> JSONResponse:
    return JSONResponse(_dump(obj))


def _err(status: int, code: str, message: str, fix: str | None = None, data: dict[str, Any] | None = None
         ) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "fix": fix, "data": _dump(data or {})}},
                        status_code=status)


def _csv(value: str | None) -> list[str] | None:
    items = [v for v in (value or "").split(",") if v]
    return items or None


def _int(value: str | None, default: int | None) -> int | None:
    return int(value) if value not in (None, "") else default


def _float(value: str | None, default: float | None) -> float | None:
    return float(value) if value not in (None, "") else default


Handler = Callable[[Request], Awaitable[Any]]


def _endpoint(fn: Handler) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        try:
            res = await fn(request)
        except ServiceError as e:
            return _err(_STATUS.get(e.code, 500), e.code, e.message, e.fix, e.data)
        except ValidationError as e:
            return _err(400, "bad_request", "Invalid request body.", data={"errors": json.loads(e.json())})
        except (ValueError, json.JSONDecodeError) as e:
            return _err(400, "bad_request", str(e))
        return res if isinstance(res, Response) else _ok(res)

    endpoint.__name__ = fn.__name__
    return endpoint


async def _body(request: Request, model: type[BaseModel]) -> Any:
    raw = await request.body()
    return model.model_validate_json(raw or b"{}")


async def _login_body(request: Request) -> tuple[list[str] | None, bool]:
    """Parse a login step by hand: validation errors must never echo the input (it holds credentials)."""
    raw = await request.body()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise ValueError("The body must be a JSON object.") from None
    if not isinstance(body, dict):
        raise ValueError("The body must be a JSON object.")
    responses = body.pop("responses", None)
    trust = body.pop("trust_host_key", False)
    body.clear()
    if responses is not None and (not isinstance(responses, list) or not all(isinstance(r, str) for r in responses)):
        raise ValueError("`responses` must be a list of strings.")
    if not isinstance(trust, bool):
        raise ValueError("`trust_host_key` must be true or false.")
    return responses, trust


def studio_url(port: int, bind_host: str) -> str:
    host = "127.0.0.1" if bind_host in ("127.0.0.1", "0.0.0.0", "::", "localhost") else bind_host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


# ---------------------------------------------------------------------------
# Security middleware (pure ASGI, so SSE and MCP streaming are untouched)
# ---------------------------------------------------------------------------


def token_matches(token: str, candidate: str | None) -> bool:
    return bool(candidate) and bool(token) and hmac.compare_digest(candidate.encode(), token.encode())


LOGIN_CODE_TTL_S = 600.0
SESSION_TTL_S = 7 * 86400.0


class LoginCodes:
    """One-time codes for the `/login` URL, so the long-lived token never appears in a URL, a terminal or a chat.

    A code works once, within LOGIN_CODE_TTL_S, and lives only in this process.
    """

    def __init__(self, ttl_s: float = LOGIN_CODE_TTL_S):
        self.ttl_s = ttl_s
        self._codes: dict[str, float] = {}

    def issue(self) -> str:
        now = time.monotonic()
        self._codes = {c: t for c, t in self._codes.items() if t > now}
        code = secrets.token_urlsafe(24)
        self._codes[code] = now + self.ttl_s
        return code

    def redeem(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        for code in list(self._codes):
            if hmac.compare_digest(code.encode(), candidate.encode()):
                return self._codes.pop(code) > time.monotonic()
        return False


def allowed_hosts(port: int, bind_host: str = "127.0.0.1") -> list[str]:
    names = list(LOOPBACK_NAMES)
    if bind_host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::"):
        names.append(bind_host)
    return [f"{n}:{port}" for n in names]


class SecurityMiddleware:
    """Host and Origin checks, then auth. Two kinds (S4): ``bearer`` (the token on disk: other credit-mcp processes,
    MCP over HTTP) and ``session`` (the browser, after a one-time /login; the session id lives only in this process
    and the cookie). Only a session may approve, log in, or change things; the kind is in ``request.state.auth``."""

    def __init__(self, app: ASGIApp, token: str, hosts: list[str], sessions: dict[str, float] | None = None,
                 open_paths: tuple[str, ...] = ("/healthz", "/login")):  # fmt: skip
        self.app = app
        self.token = token.encode()
        self.hosts = set(hosts)
        self.origins = {f"http://{h}" for h in hosts}
        self.sessions = sessions if sessions is not None else {}  # session id -> expiry (time.time())
        self.open_paths = open_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if headers.get("host") not in self.hosts:
            await PlainTextResponse("Invalid Host header", status_code=421)(scope, receive, send)
            return
        origin = headers.get("origin")
        if origin is not None and origin not in self.origins:  # any method: a page elsewhere must not read us
            await PlainTextResponse("Cross-origin request refused", status_code=403)(scope, receive, send)
            return
        kind = self._auth_kind(headers)
        if scope["path"] in self.open_paths or kind:
            scope.setdefault("state", {})["auth"] = kind
            await self.app(scope, receive, send)
            return
        if scope["path"] == "/":  # a person opening the page: say what to do, in words (credit-gui DESIGN §5.13)
            await PlainTextResponse(NOT_LOGGED_IN, status_code=401)(scope, receive, send)
            return
        await JSONResponse({"error": {"code": "unauthorized", "message": "Missing or invalid token.",
                                      "fix": "Open the /login link credit-studio printed, or send "
                                             "Authorization: Bearer <contents of $CREDIT_MCP_HOME/token>."}},
                           status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)

    def check(self, candidate: str | None) -> bool:
        return token_matches(self.token.decode(), candidate)

    def _auth_kind(self, headers: dict[str, str]) -> Literal["bearer", "session"] | None:
        cookie = headers.get("cookie")  # a valid browser session wins: it is the stronger credential
        if cookie:
            jar = SimpleCookie()
            with contextlib.suppress(Exception):
                jar.load(cookie)
            morsel = jar.get(COOKIE)
            now = time.time()
            for sid, exp in list(self.sessions.items()):
                if exp < now:
                    self.sessions.pop(sid, None)
                elif morsel is not None and hmac.compare_digest(morsel.value.encode(), sid.encode()):
                    return "session"
        auth = headers.get("authorization", "")
        if auth[:7].lower() == "bearer " and self.check(auth[7:].strip()):
            return "bearer"
        return None


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


class EventStream:
    """`GET /events`: LocalEvents as SSE. Ends when the service's subscription ends, the client leaves, or the
    client stops reading (a send blocked for `send_timeout_s`)."""

    def __init__(self, service: ServiceAPI, keepalive_s: float = 15.0, send_timeout_s: float = 30.0):
        self.service = service
        self.keepalive_s = keepalive_s
        self.send_timeout_s = send_timeout_s

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        q = request.query_params
        try:
            last = request.headers.get("last-event-id") or q.get("after")
            after = int(last) if last not in (None, "") else None
        except ValueError:
            await _err(400, "bad_request", "Last-Event-ID / after must be an integer")(scope, receive, send)
            return
        runs, types = _csv(q.get("runs")), _csv(q.get("types"))
        lock = anyio.Lock()
        last_sent = after or 0

        async def raw_send(message: Message) -> None:
            with anyio.fail_after(self.send_timeout_s):
                await send(message)

        async def write(chunk: str) -> None:
            async with lock:
                await raw_send({"type": "http.response.body", "body": chunk.encode(), "more_body": True})

        async def pump(tg: anyio.abc.TaskGroup) -> None:
            nonlocal last_sent
            await write("retry: 3000\n\n")
            stream = self.service.subscribe(run_ids=runs, types=types, after=after)
            try:
                async with _aclosing(stream):
                    async for ev in stream:
                        if ev.seq <= last_sent:  # replay-to-live handoff may repeat an event
                            continue
                        await write(f"id: {ev.seq}\ndata: {ev.model_dump_json()}\n\n")
                        last_sent = ev.seq
            except ServiceError as e:
                await write(f"event: error\ndata: {json.dumps({'code': e.code, 'message': e.message})}\n\n")
            tg.cancel_scope.cancel()

        async def keepalive() -> None:
            while True:
                await anyio.sleep(self.keepalive_s)
                await write(": keepalive\n\n")

        async def watch_disconnect(tg: anyio.abc.TaskGroup) -> None:
            while True:
                message: Message = await receive()
                if message["type"] == "http.disconnect":
                    tg.cancel_scope.cancel()
                    return

        await raw_send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/event-stream; charset=utf-8"), (b"cache-control", b"no-store"),
            (b"x-accel-buffering", b"no")]})
        stalled = False
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(pump, tg)
                tg.start_soon(keepalive)
                tg.start_soon(watch_disconnect, tg)
        except* TimeoutError:
            stalled = True
            logger.info("SSE client stopped reading for %.0f s; closing the stream", self.send_timeout_s)
        if not stalled:
            with anyio.CancelScope(shield=True), anyio.move_on_after(5):
                try:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                except Exception:
                    pass


class _GuiAssets:
    """The GUI's hashed assets. Plain 404s when the GUI wasn't built (StaticFiles raises on a missing directory)."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.files = StaticFiles(directory=directory, check_dir=False)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.directory.is_dir():
            await PlainTextResponse("Not found", status_code=404)(scope, receive, send)
            return
        await self.files(scope, receive, send)


def _aclosing(stream: Any) -> Any:
    return contextlib.aclosing(stream) if hasattr(stream, "aclose") else contextlib.nullcontext(stream)


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------


def create_app(
    service: ServiceAPI,
    token: str,
    *,
    port: int = 8765,
    bind_host: str = "127.0.0.1",
    keepalive_s: float = 15.0,
    manage_service: bool = True,
    home: str | Path | None = None,
    gui_dir: str | Path | None = None,
) -> Starlette:
    """Build the studio ASGI app. `manage_service` makes the app lifespan call `service.start()`/`stop()`.

    `home` is where `studio.json` goes (default: the service's own `home`; a service without one, like the test
    fakes, gets no discovery file). `gui_dir` holds the built GUI (default `GUI_DIR`); without an `index.html` there,
    `/` serves the placeholder page."""
    gui = Path(gui_dir) if gui_dir is not None else GUI_DIR
    gui_index = gui / "index.html"
    hosts = allowed_hosts(port, bind_host)
    url = studio_url(port, bind_host)
    studio_home = home if home is not None else getattr(service, "home", None)
    mcp = build_server(service)
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        host=bind_host,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=[f"http://{h}" for h in hosts]
        ),
    )
    s = service
    login_codes = LoginCodes()
    sessions: dict[str, float] = {}

    def session_only(r: Request, what: str) -> None:
        if getattr(r.state, "auth", None) != "session":
            raise ServiceError("approval_required", f"{what} needs a person in CREDIT Studio's browser tab.",
                               fix="Ask for it through an MCP tool (it queues an approval), or do it in the studio.")
    async def did(r: Request, kind: str, text: str, **refs: Any) -> None:
        """Log something the person did in the browser (Amendment 10). Never fails the request it describes."""
        if getattr(r.state, "auth", None) != "session":
            return
        data = refs.pop("data", None)
        with contextlib.suppress(Exception):
            await s.record_activity("user", kind, text, data=data, **refs)

    shown = "127.0.0.1" if bind_host in ("127.0.0.1", "0.0.0.0", "::") else bind_host

    async def login_link(r: Request) -> Any:
        # A link makes a new browser session, which can approve: the token must never get one (S4 review 1.1).
        session_only(r, "A login link for another browser")
        return {"url": f"http://{shown}:{port}/login?t={login_codes.issue()}", "expires_in_s": login_codes.ttl_s}

    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True})

    async def login(request: Request) -> Response:
        if not login_codes.redeem(request.query_params.get("t")):
            return PlainTextResponse("This login link is invalid, used or expired. Press Enter in the terminal "
                                     "where credit-studio runs for a new one.", status_code=401)
        resp = HTMLResponse(LOGGED_IN_HTML, headers=LOGGED_IN_HEADERS)
        sid = secrets.token_urlsafe(32)  # not the token: a session can approve, the token on disk can't (S4)
        sessions[sid] = time.time() + SESSION_TTL_S
        resp.set_cookie(COOKIE, sid, httponly=True, samesite="strict", path="/")
        return resp

    async def index(request: Request) -> Response:
        if gui_index.is_file():
            return FileResponse(gui_index, media_type="text/html; charset=utf-8", headers=GUI_HEADERS)
        return HTMLResponse(INDEX_HTML)

    async def favicon(request: Request) -> Response:
        icon = gui / "favicon.svg"
        if not icon.is_file():
            return PlainTextResponse("Not found", status_code=404)
        return FileResponse(icon, media_type="image/svg+xml", headers={"X-Content-Type-Options": "nosniff"})

    # ---- API handlers ----------------------------------------------------------
    async def hosts_(r: Request) -> Any:
        return s.hosts()

    async def connection(r: Request) -> Any:
        return await s.connection_status(r.query_params.get("host"))

    async def sync(r: Request) -> Any:
        b = await _body(r, SyncRequest)
        res = await s.sync(host=b.host, run_ids=b.run_ids)
        await did(r, "sync", f"Synced {b.host}" if b.host else "Synced", host=b.host)
        return res

    async def system(r: Request) -> Any:
        return await s.describe_system(r.query_params.get("host"))

    async def components(r: Request) -> Any:
        return await s.list_components(host=r.query_params.get("host"), kind=r.query_params.get("kind"))

    async def component(r: Request) -> Any:
        return await s.describe_component(r.path_params["kind"], r.path_params["key"], host=r.query_params.get("host"))

    async def docs(r: Request) -> Any:
        return await s.list_docs(r.query_params.get("host"))

    async def doc(r: Request) -> Any:
        return {"page": r.path_params["page"], "text": await s.read_doc(r.path_params["page"],
                                                                         host=r.query_params.get("host"))}

    async def examples(r: Request) -> Any:
        return await s.list_examples(r.query_params.get("host"))

    async def runs(r: Request) -> Any:
        q = r.query_params
        return await s.list_runs(host=q.get("host"), states=_csv(q.get("states")),
                                 max_age_s=_float(q.get("max_age_s"), 300))

    async def run(r: Request) -> Any:
        return await s.get_run(r.path_params["run_id"], max_age_s=_float(r.query_params.get("max_age_s"), 60))

    async def metrics(r: Request) -> Any:
        q = r.query_params
        source = q.get("source", "epoch")
        if source not in ("epoch", "progress"):
            raise ValueError("source must be epoch or progress")
        return await s.get_metrics(r.path_params["run_id"], source=source, columns=_csv(q.get("columns")),
                                   buckets=_int(q.get("buckets"), 1500) or 1500, t0=q.get("t0"), t1=q.get("t1"),
                                   max_age_s=_float(q.get("max_age_s"), 60))

    async def run_events(r: Request) -> Any:
        q = r.query_params
        return await s.get_events(run_id=r.path_params["run_id"], after=_int(q.get("after"), 0) or 0,
                                  types=_csv(q.get("types")), limit=_int(q.get("limit"), 500) or 500)

    async def all_events(r: Request) -> Any:
        q = r.query_params
        return await s.get_events(run_id=q.get("run_id"), after=_int(q.get("after"), 0) or 0,
                                  types=_csv(q.get("types")), limit=_int(q.get("limit"), 500) or 500)

    async def logs(r: Request) -> Any:
        q = r.query_params
        return await s.get_logs(r.path_params["run_id"], job_key=q.get("job_key"),
                                tail_bytes=_int(q.get("tail_bytes"), 65536) or 65536, grep=q.get("grep"))

    async def outputs(r: Request) -> Any:
        return await s.list_outputs(r.path_params["run_id"], max_age_s=_float(r.query_params.get("max_age_s"), 300))

    async def diagnosis(r: Request) -> Any:
        return await s.diagnose_run(r.path_params["run_id"])

    async def cancel(r: Request) -> Any:
        session_only(r, "Cancelling a run")
        b = await _body(r, CancelRequest)
        rid = r.path_params["run_id"]
        res = await s.cancel_run(rid, scope=b.scope)
        await did(r, "run.cancelled", f"Cancelled {'the pending jobs of ' if b.scope == 'pending' else ''}run {rid}",
                  run_id=rid)  # fmt: skip
        return res

    async def resume(r: Request) -> Any:
        b = await _body(r, ResumeRequest)
        return await s.resume_run(r.path_params["run_id"], options=b.options)

    async def render(r: Request) -> Any:
        b = await _body(r, RenderRequest)
        return await s.render_fields(r.path_params["run_id"], b.fields, level=b.level, checkpoint=b.checkpoint,
                                     sample_date=b.sample_date, denorm=b.denorm)

    async def adopt(r: Request) -> Any:
        session_only(r, "Adopting a run")
        b = await _body(r, AdoptRequest)
        res = await s.adopt_run(b.save_loc, config=b.config, kind=b.kind, name=b.name, job_ids=b.job_ids,
                                scheduler=b.scheduler, host=b.host)
        await did(r, "run.adopted", f"Adopted {b.save_loc} as run {res.run_id}", run_id=res.run_id,
                  save_loc=b.save_loc, host=res.host)  # fmt: skip
        return res

    async def plan(r: Request) -> Any:
        b = await _body(r, PlanRequest)
        return await s.plan_run(b.kind, b.config, scheduler=b.scheduler, cluster=b.cluster, options=b.options,
                                host=b.host)

    async def start(r: Request) -> Any:
        session_only(r, "Starting a run")
        b = await _body(r, StartRequest)  # a typed confirmation only ever comes from the browser session
        res = await s.start_run(r.path_params["plan_id"], created_by="gui", confirm_gpu_hours=b.confirm_gpu_hours)
        await did(r, "run.started", f"Submitted {res.kind} run {res.run_id} ({res.name})", run_id=res.run_id,
                  save_loc=res.save_loc, host=res.host)  # fmt: skip
        return res

    async def config_read(r: Request) -> Any:
        path = r.query_params.get("path")
        if not path:
            raise ValueError("path is required")
        return await s.read_config(path, host=r.query_params.get("host"))

    async def config_write(r: Request) -> Any:
        session_only(r, "Writing a config")
        b = await _body(r, WriteRequest)
        res = await s.write_config(b.path, b.text, if_sha256=b.if_sha256, check=b.check, host=b.host)
        await did(r, "config.saved", f"Saved {b.path} (edited as text)", path=b.path, host=b.host)
        return res

    async def config_check(r: Request) -> Any:
        b = await _body(r, CheckRequest)
        return await s.check_config(path=b.path, yaml_text=b.yaml_text, deep=b.deep, host=b.host)

    async def config_edit(r: Request) -> Any:
        b = await _body(r, EditRequest)
        if b.write:
            session_only(r, "Writing a config")
        res = await s.edit_config(b.path, b.ops, write=b.write, if_sha256=b.if_sha256, check=b.check, host=b.host)
        if b.write:
            n = len(b.ops)
            await did(r, "config.saved", f"Saved {n} change{'' if n == 1 else 's'} to {b.path}", path=b.path,
                      host=b.host, data={"ops": [o.model_dump(mode="json") for o in b.ops[:30]]})  # fmt: skip
        return res

    async def config_create(r: Request) -> Any:
        session_only(r, "Creating a config")
        b = await _body(r, CreateConfigRequest)
        res = await s.create_config(b.path, b.state, write=b.write, host=b.host)
        if b.write:
            await did(r, "config.created", f"Created {b.path}", path=b.path, host=b.host)
        return res

    async def config_copy(r: Request) -> Any:
        session_only(r, "Copying a template")
        b = await _body(r, CopyTemplateRequest)
        res = await s.copy_template(b.name, b.dest, check=b.check, host=b.host)
        await did(r, "template.copied", f"Copied example {b.name} to {b.dest}", path=b.dest, host=b.host)
        return res

    async def config_convert(r: Request) -> Any:
        session_only(r, "Converting a config")
        b = await _body(r, ConvertRequest)
        res = await s.convert_config(b.path, output=b.output, answers=b.answers, host=b.host)
        await did(r, "config.converted", f"Converted {b.path} to a gen2 config" + (f" at {b.output}" if b.output
                  else ""), path=b.output or b.path, host=b.host)  # fmt: skip
        return res

    async def files(r: Request) -> Any:
        q = r.query_params
        if not q.get("path"):
            raise ValueError("path is required")
        return await s.list_files(q["path"], pattern=q.get("pattern", "*"), host=q.get("host"))

    async def file(r: Request) -> Any:
        q = r.query_params
        if not q.get("path"):
            raise ValueError("path is required")
        return await s.read_file(q["path"], offset=_int(q.get("offset"), 0) or 0,
                                 length=_int(q.get("length"), 1048576) or 1048576, host=q.get("host"))

    # ---- in-process SSH login and delegation (A7) ------------------------------
    async def login_begin(r: Request) -> Any:
        session_only(r, "Logging in")
        return await s.begin_login(r.path_params["host"])

    async def login_continue(r: Request) -> Any:
        session_only(r, "Logging in")
        responses, trust = await _login_body(r)
        try:
            res = await s.continue_login(r.path_params["host"], r.path_params["login_id"], responses=responses,
                                         trust_host_key=trust)
        finally:
            responses = None
        if isinstance(res, dict) and res.get("state") == "connected":
            await did(r, "host.connected", f"Connected to {r.path_params['host']}", host=r.path_params["host"])
        return res

    async def logout(r: Request) -> Any:
        session_only(r, "Logging out")
        await s.logout(r.path_params["host"])
        await did(r, "host.disconnected", f"Disconnected from {r.path_params['host']}", host=r.path_params["host"])
        return {"ok": True}

    async def remote(r: Request) -> Any:
        b = await _body(r, RemoteRequest)
        if b.verb in MUTATING_VERBS or (b.verb == "build_config" and (b.request or {}).get("write")):
            raise ServiceError("approval_required", f"credit.remote {b.verb} changes things on HPC, so it isn't "
                               "available to other processes.", fix="Use the MCP tool: it queues an approval in "
                               "CREDIT Studio.")  # fmt: skip
        return await s.remote_call(r.path_params["host"], b.verb, b.request, timeout_s=b.timeout_s)

    # ---- approvals (S4) -------------------------------------------------------
    async def approvals(r: Request) -> Any:
        states = [x for x in (r.query_params.get("states") or "").split(",") if x]
        return await s.list_approvals(states or None)

    async def approval_request(r: Request) -> Any:
        """Any authenticated client may ask (the token's whole power here); only a session may decide."""
        b = await _body(r, ApprovalRequest)
        return await s.request_approval(b.action, b.args, requested_by=b.requested_by or "mcp")

    async def approval(r: Request) -> Any:
        return await s.get_approval(r.path_params["approval_id"])

    async def approval_decide(r: Request) -> Any:
        session_only(r, "Approving")
        b = await _body(r, DecideRequest)
        if r.path_params["decision"] not in ("approve", "reject"):
            raise ValueError("decision must be approve or reject")
        approve = r.path_params["decision"] == "approve"
        res = await s.decide_approval(r.path_params["approval_id"], approve, confirm_gpu_hours=b.confirm_gpu_hours,
                                      decided_by="studio")  # fmt: skip
        title = str((res.get("summary") or {}).get("title") or res.get("action") or "an action")
        outcome = {"failed": " (it failed)", "pending": " (it needs the GPU-hours typed)"}.get(res.get("state"), "")
        args = res.get("args") or {}
        await did(r, "approval.decided", f"{'Approved' if approve else 'Rejected'} Claude's request: {title}{outcome}",
                  run_id=args.get("run_id") if isinstance(args.get("run_id"), str) else None, host=res.get("host"),
                  path=args.get("path") if isinstance(args.get("path"), str) else None,
                  data={"approval_id": res.get("approval_id"), "action": res.get("action"), "approved": approve,
                        "state": res.get("state")})  # fmt: skip
        return res

    # ---- Claude's guide (Amendment 11) -------------------------------------------------------------------
    async def guide_get(r: Request) -> Any:
        return await s.get_guide()

    async def guide_set(r: Request) -> Any:
        b = await _body(r, GuideRequest)
        return await s.set_guide(b.steps, mode=b.mode)

    async def guide_pop(r: Request) -> Any:
        session_only(r, "Following a guide")
        b = await _body(r, GuidePopRequest)
        before = await s.get_guide()
        after = await s.pop_guide(b.id, how=b.how)
        if after.done > before.done:
            step, n = before.steps[0], before.done + len(before.steps)
            what = f"{step.target}" + (f" ({step.note})" if step.note else "")
            end = " That was the last step." if not after.steps else ""
            await did(r, f"guide.{b.how}", f"{'Clicked' if b.how == 'clicked' else 'Skipped'} {what}: step "
                      f"{before.done + 1} of {n} of Claude's guide.{end}", save_loc=step.save_loc,
                      run_id=step.run_id, data={"target": step.target, "left": len(after.steps)})  # fmt: skip
        return after

    async def guide_clear(r: Request) -> Any:
        session = getattr(r.state, "auth", None) == "session"
        before = await s.get_guide()
        after = await s.clear_guide(by_user=session)
        if before.steps:
            await did(r, "guide.stopped", f"Stopped Claude's guide with {len(before.steps)} step"
                      f"{'' if len(before.steps) == 1 else 's'} left", data={"left": len(before.steps)})  # fmt: skip
        return after

    # ---- the bridge between agents and the GUI (Amendment 10) ---------------------------------------------
    async def activity_list(r: Request) -> Any:
        q = r.query_params
        return await s.list_activity(limit=_int(q.get("limit"), 200) or 200, before=_int(q.get("before"), None))

    async def activity_add(r: Request) -> Any:
        b = await _body(r, ActivityRequest)
        session = getattr(r.state, "auth", None) == "session"
        allowed = GUI_ACTIVITY_KINDS if session else AGENT_ACTIVITY_KINDS
        if b.kind not in allowed:
            raise ValueError(f"kind must be one of {', '.join(sorted(allowed))}")
        if len(json.dumps(b.data, default=str)) > MAX_ACTIVITY_DATA:
            raise ValueError("data is too large")
        return await s.record_activity("user" if session else "agent", b.kind, b.text, key=b.key, run_id=b.run_id,
                                       save_loc=b.save_loc, path=b.path, host=b.host, data=b.data)  # fmt: skip

    async def focus_put(r: Request) -> Any:
        session_only(r, "Reporting what the GUI shows")
        b = await _body(r, FocusRequest)
        await s.set_focus(b.model_dump(mode="json"))
        return {"ok": True}

    async def studio_context(r: Request) -> Any:
        q = r.query_params
        # Reading as the browser never moves the agents' cursor: only an agent's read flushes.
        mark = q.get("mark_seen", "1") not in ("0", "false") and getattr(r.state, "auth", None) != "session"
        return await s.studio_context(mark_seen=mark, limit=_int(q.get("limit"), 30) or 30)

    async def studio_show(r: Request) -> Any:
        b = await _body(r, ShowRequest)
        return await s.show_in_studio(run_id=b.run_id, save_loc=b.save_loc, tab=b.tab, note=b.note)

    E = _endpoint
    routes = [
        Route("/healthz", healthz),
        Route("/login", login),
        Route("/", index),
        Route("/favicon.svg", favicon),
        Mount("/assets", app=_GuiAssets(gui / "assets"), name="gui-assets"),
        Route("/events", EventStream(service, keepalive_s=keepalive_s)),
        Route("/api/hosts", E(hosts_)),
        Route("/api/connection", E(connection)),
        Route("/api/sync", E(sync), methods=["POST"]),
        Route("/api/system", E(system)),
        Route("/api/components", E(components)),
        Route("/api/components/{kind}/{key}", E(component)),
        Route("/api/docs", E(docs)),
        Route("/api/docs/{page}", E(doc)),
        Route("/api/examples", E(examples)),
        Route("/api/events", E(all_events)),
        Route("/api/runs", E(runs)),
        Route("/api/runs/adopt", E(adopt), methods=["POST"]),
        Route("/api/runs/{run_id}", E(run)),
        Route("/api/runs/{run_id}/metrics", E(metrics)),
        Route("/api/runs/{run_id}/events", E(run_events)),
        Route("/api/runs/{run_id}/logs", E(logs)),
        Route("/api/runs/{run_id}/outputs", E(outputs)),
        Route("/api/runs/{run_id}/diagnosis", E(diagnosis)),
        Route("/api/runs/{run_id}/cancel", E(cancel), methods=["POST"]),
        Route("/api/runs/{run_id}/resume", E(resume), methods=["POST"]),
        Route("/api/runs/{run_id}/render", E(render), methods=["POST"]),
        Route("/api/plans", E(plan), methods=["POST"]),
        Route("/api/plans/{plan_id}/start", E(start), methods=["POST"]),
        Route("/api/configs", E(config_read)),
        Route("/api/configs", E(config_write), methods=["PUT"]),
        Route("/api/configs/check", E(config_check), methods=["POST"]),
        Route("/api/configs/edit", E(config_edit), methods=["POST"]),
        Route("/api/configs/create", E(config_create), methods=["POST"]),
        Route("/api/configs/copy-template", E(config_copy), methods=["POST"]),
        Route("/api/configs/convert", E(config_convert), methods=["POST"]),
        Route("/api/files", E(files)),
        Route("/api/file", E(file)),
        Route("/api/hosts/{host}/login", E(login_begin), methods=["POST"]),
        Route("/api/hosts/{host}/login/{login_id}", E(login_continue), methods=["POST"]),
        Route("/api/hosts/{host}/logout", E(logout), methods=["POST"]),
        Route("/api/remote/{host}", E(remote), methods=["POST"]),
        Route("/api/login-link", E(login_link), methods=["POST"]),
        Route("/api/approvals", E(approvals)),
        Route("/api/approvals", E(approval_request), methods=["POST"]),
        Route("/api/approvals/{approval_id}", E(approval)),
        Route("/api/approvals/{approval_id}/{decision:str}", E(approval_decide), methods=["POST"]),
        Route("/api/activity", E(activity_list)),
        Route("/api/activity", E(activity_add), methods=["POST"]),
        Route("/api/studio/focus", E(focus_put), methods=["PUT"]),
        Route("/api/studio/context", E(studio_context)),
        Route("/api/studio/show", E(studio_show), methods=["POST"]),
        Route("/api/studio/guide", E(guide_get)),
        Route("/api/studio/guide", E(guide_set), methods=["PUT"]),
        Route("/api/studio/guide", E(guide_clear), methods=["DELETE"]),
        Route("/api/studio/guide/pop", E(guide_pop), methods=["POST"]),
        *mcp_app.routes,
    ]

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        mark = getattr(service, "set_studio", None)
        if callable(mark):
            mark(url)  # before start(): the studio takes ownership from an earlier stdio credit-mcp
        if manage_service:
            await service.start()
        wrote = False
        try:
            if studio_home is not None:
                write_studio_info(studio_home, url)
                wrote = True
            async with mcp.session_manager.run():
                yield
        finally:
            if wrote:
                remove_studio_info(studio_home)
            if manage_service:
                await service.stop()

    app = Starlette(routes=routes, lifespan=lifespan,
                    middleware=[Middleware(SecurityMiddleware, token=token, hosts=hosts, sessions=sessions)])
    app.state.mcp = mcp
    app.state.login_codes = login_codes
    return app


INDEX_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>CREDIT Studio</title>
<style>
:root{--bg:#fff;--fg:#1d2330;--muted:#5d6676;--line:#d9dee7;--accent:#1f5fbf;--bad:#b42318;--ok:#067647;--panel:#f6f8fb}
@media (prefers-color-scheme:dark){:root{--bg:#15181e;--fg:#e6e9ef;--muted:#9aa3b2;--line:#2c323d;--accent:#7aa7ff;
--bad:#ff8a80;--ok:#6fd49b;--panel:#1c2028}}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,sans-serif}
table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line)}
.muted{color:var(--muted);font-size:12px}
button{font:inherit;padding:4px 12px;border:1px solid var(--line);border-radius:6px;background:var(--panel);color:var(--fg);
cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
input{font:inherit;padding:4px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);
width:100%;box-sizing:border-box}
.state-connected{color:var(--ok)}.state-needs_login,.state-unreachable{color:var(--bad)}
#dlg{max-width:420px;width:calc(100% - 32px);border:1px solid var(--line);border-radius:10px;background:var(--bg);
color:var(--fg);padding:16px}
#dlg::backdrop{background:rgba(0,0,0,.4)}
#dlg label{display:block;margin:10px 0 4px}
#dlg .row{display:flex;gap:8px;justify-content:flex-end;margin-top:14px}
#dlg pre{white-space:pre-wrap;font:12px/1.4 ui-monospace,monospace;background:var(--panel);padding:8px;border-radius:6px}
.err{color:var(--bad)}
.card{border:1px solid var(--line);border-radius:10px;padding:12px;margin:8px 0;background:var(--panel)}
.card h3{margin:0 0 6px;font-size:15px}.card pre{white-space:pre-wrap;font:12px/1.4 ui-monospace,monospace;
max-height:320px;overflow:auto;background:var(--bg);padding:8px;border-radius:6px}
.card .row{display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap}.card input{max-width:180px}
</style></head><body>
<h1>CREDIT Studio</h1>
<h2>Hosts</h2>
<p class="muted">Connect logs in to an HPC host from this window. The session lives only in this studio process;
other credit-mcp processes (for example Claude's) send their requests through it.</p>
<table><thead><tr><th>Host</th><th>Status</th><th>Detail</th><th></th></tr></thead><tbody id="hosts"></tbody></table>
<h2>Approvals</h2>
<p class="muted">Requests from Claude (or any MCP client) to submit, cancel or adopt runs, or to write configs. Nothing
happens until you approve it here. What you see is built from the plan and the files, not from the request's own
words.</p>
<div id="approvals"><p class="muted">Nothing waiting.</p></div>
<p class="muted">Another browser? <button type="button" id="newlink">Make a one-time login link</button>
<code id="link"></code></p>
<h2>Runs</h2>
<p class="muted">Placeholder: the run list from <code>/api/runs</code>, refreshed by <code>/events</code>.
MCP clients connect to <code>/mcp</code> with the bearer token in <code>$CREDIT_MCP_HOME/token</code>.</p>
<p id="msg" class="muted">Loading...</p>
<table><thead><tr><th>Run</th><th>Kind</th><th>State</th><th>Detail</th><th>Health</th><th>As of</th></tr></thead>
<tbody id="runs"></tbody></table>
<dialog id="dlg"><form id="form" autocomplete="off">
<h3 id="dlg-title">Connect</h3>
<div id="dlg-body"></div>
<p id="dlg-err" class="err"></p>
<div class="row"><button type="button" id="dlg-cancel">Cancel</button>
<button type="submit" class="primary" id="dlg-ok">Continue</button></div>
</form></dialog>
<script>
const $ = id => document.getElementById(id);
function el(tag, props, text){ const e = document.createElement(tag); Object.assign(e, props || {});
  if(text !== undefined) e.textContent = text; return e; }
async function api(method, path, body){
  const r = await fetch(path, {method, credentials:'same-origin', headers: body ? {'Content-Type':'application/json'} : {},
                               body: body ? JSON.stringify(body) : undefined});
  let data = null; try { data = await r.json(); } catch(e) {}
  if(!r.ok){ const err = (data && data.error) || {}; throw new Error(err.message || ('HTTP ' + r.status)); }
  return data;
}
async function loadHosts(){
  let rows;
  try { rows = await api('GET', '/api/connection'); } catch(e) { return; }
  const tb = $('hosts'); tb.replaceChildren();
  for(const h of rows){
    const tr = tb.insertRow();
    tr.insertCell().textContent = h.host;
    const st = tr.insertCell(); st.textContent = h.state; st.className = 'state-' + h.state;
    let detail = h.detail || '';
    if(h.state === 'connected' && h.master_age_s != null) detail += ' · up ' + Math.round(h.master_age_s / 60) + ' min';
    tr.insertCell().textContent = detail;
    const act = tr.insertCell();
    if(h.transport === 'inproc'){
      if(h.state === 'connected'){
        const b = el('button', {type:'button'}, 'Disconnect');
        b.onclick = async () => { b.disabled = true; try { await api('POST', '/api/hosts/' + encodeURIComponent(h.host) + '/logout'); }
          catch(e) { alert(e.message); } loadHosts(); };
        act.append(b);
      } else {
        const b = el('button', {type:'button', className:'primary'}, 'Connect');
        b.onclick = () => connect(h.host); act.append(b);
      }
    }
  }
}
let login = null;  // {host, id, state}
function closeDialog(){ login = null; $('dlg-body').replaceChildren(); $('dlg-err').textContent = '';
  if($('dlg').open) $('dlg').close(); loadHosts(); }
function render(host, res){
  login = {host, id: res.login_id, state: res.state};
  const body = $('dlg-body'); body.replaceChildren(); $('dlg-err').textContent = '';
  $('dlg-title').textContent = 'Connect to ' + host;
  $('dlg-ok').disabled = false; $('dlg-ok').textContent = 'Continue';
  if(res.state === 'confirm_host_key'){
    body.append(el('p', {}, 'First connection to ' + host + '. Check that this host key fingerprint matches the one your '
      + 'HPC center publishes before you trust it:'));
    body.append(el('pre', {}, (res.host_key.type || '') + '\\n' + (res.host_key.fingerprint || '')));
    $('dlg-ok').textContent = 'Trust and continue';
  } else if(res.state === 'prompt'){
    if(res.instructions) body.append(el('pre', {}, res.instructions));
    res.prompts.forEach((p, i) => {
      const id = 'resp-' + i;
      body.append(el('label', {htmlFor: id}, p.prompt));
      const inp = el('input', {id, name: id, type: p.echo ? 'text' : 'password', autocomplete: p.echo ? 'off' : 'one-time-code',
                                spellcheck: false});
      body.append(inp); if(i === 0) setTimeout(() => inp.focus(), 0);
    });
  } else if(res.state === 'connected'){
    closeDialog(); return;
  } else {
    $('dlg-err').textContent = res.error || 'Login failed.';
    $('dlg-ok').disabled = true; login = null;
  }
  if(!$('dlg').open) $('dlg').showModal();
}
async function connect(host){
  $('dlg-body').replaceChildren(el('p', {className:'muted'}, 'Connecting to ' + host + '...'));
  $('dlg-err').textContent = ''; $('dlg-title').textContent = 'Connect to ' + host; $('dlg-ok').disabled = true;
  if(!$('dlg').open) $('dlg').showModal();
  try { render(host, await api('POST', '/api/hosts/' + encodeURIComponent(host) + '/login')); }
  catch(e) { $('dlg-err').textContent = e.message; }
}
$('form').addEventListener('submit', async ev => {
  ev.preventDefault();
  if(!login) return;
  let body;
  if(login.state === 'confirm_host_key'){ body = {trust_host_key: true}; }
  else {
    const inputs = Array.from($('dlg-body').querySelectorAll('input'));
    body = {responses: inputs.map(i => i.value)};
    inputs.forEach(i => { i.value = ''; });  // don't keep credentials in the page
  }
  const {host, id} = login;
  $('dlg-ok').disabled = true;
  $('dlg-body').replaceChildren(el('p', {className:'muted'}, 'Waiting for ' + host + ' (approve the Duo request if one was sent)...'));
  try { render(host, await api('POST', '/api/hosts/' + encodeURIComponent(host) + '/login/' + encodeURIComponent(id), body)); }
  catch(e) { $('dlg-err').textContent = e.message; login = null; }
  body = null;
});
$('dlg-cancel').onclick = closeDialog;
$('dlg').addEventListener('cancel', () => { login = null; setTimeout(loadHosts, 0); });
async function load(){
  const r = await fetch('/api/runs', {credentials:'same-origin'});
  const msg = $('msg');
  if(!r.ok){ msg.textContent = r.status === 401 ? 'Not logged in: open the /login link credit-studio printed.' : 'Error ' + r.status; return; }
  const runs = await r.json(); const tb = $('runs'); tb.replaceChildren();
  for(const x of runs){ const tr = tb.insertRow();
    [x.name + ' (' + x.run_id + ')', x.kind, x.state + (x.stale ? ' (stale)' : ''), x.detail || '',
     (x.health || []).join(', '), x.as_of || ''].forEach(t => { tr.insertCell().textContent = t; }); }
  msg.textContent = runs.length + ' runs';
}
function approvalCard(a){
  const s = a.summary || {}, card = el('div', {className:'card'});
  card.append(el('h3', {}, s.title || a.action));
  card.append(el('p', {className:'muted'}, 'Requested by ' + (a.requested_by || '?') + ' on ' + (a.host || '?') + ' · '
    + new Date(a.created_at * 1000).toLocaleString() + ' · ' + a.approval_id));
  const plan = s.plan, b = s.budgets || {}, gpu = s.gpu_hours;
  if(plan){
    const t = plan.target || {};
    card.append(el('p', {}, ['account', 'queue', 'nodes', 'gpus', 'walltime'].filter(k => t[k] != null)
      .map(k => k + ' ' + t[k]).join(' · ') + ' · config ' + plan.config));
    if(b.max_gpu_hours_per_plan != null || b.max_gpu_hours_per_day != null)
      card.append(el('p', {className:'muted'}, 'Budget: ' + (b.max_gpu_hours_per_plan ?? '∞') + ' GPU-h per plan, '
        + (b.max_gpu_hours_per_day ?? '∞') + ' per day'));
    for(const j of plan.jobs || []){
      const d = el('details'); d.append(el('summary', {}, 'Job ' + j.index + ' script'), el('pre', {}, j.script));
      card.append(d);
    }
  }
  if(s.diff) card.append(el('pre', {}, s.diff));
  if(s.jobs) card.append(el('p', {}, 'Jobs: ' + (s.jobs.join(', ') || 'none live')));
  if(a.error) card.append(el('p', {className:'err'}, a.error.message || a.error.code));
  const row = el('div', {className:'row'});
  const refused = a.error && a.error.code === 'over_budget' && ((a.error.data || {}).kind === 'per_plan'
                  || /per-plan limit/.test(a.error.message || ''));
  const over = plan && gpu != null && (refused || (b.max_gpu_hours_per_plan != null && gpu > b.max_gpu_hours_per_plan));
  let typed = null;
  if(over){
    row.append(el('label', {}, 'Over the per-plan budget: type ' + gpu + ' to confirm'));
    typed = el('input', {inputMode:'decimal', autocomplete:'off'}); row.append(typed);
  }
  const ok = el('button', {type:'button', className:'primary'}, a.action === 'start_run' ? 'Approve and submit' : 'Approve');
  const no = el('button', {type:'button'}, 'Reject');
  const busy = a.state === 'running'; ok.disabled = no.disabled = busy;
  if(busy) row.append(el('span', {className:'muted'}, 'Running...'));
  ok.onclick = async () => {
    const body = {};
    if(over){ if(parseFloat(typed.value) !== gpu){ alert('Type ' + gpu + ' to approve this plan.'); return; }
              body.confirm_gpu_hours = gpu; }
    ok.disabled = no.disabled = true;
    try { const r = await api('POST', '/api/approvals/' + encodeURIComponent(a.approval_id) + '/approve', body);
          if(r.state === 'failed') alert('Approved, but it failed: ' + ((r.error || {}).message || '')); }
    catch(e) { alert(e.message); }
    loadApprovals(); load();
  };
  no.onclick = async () => { ok.disabled = no.disabled = true;
    try { await api('POST', '/api/approvals/' + encodeURIComponent(a.approval_id) + '/reject'); } catch(e) { alert(e.message); }
    loadApprovals(); };
  row.append(ok, no); card.append(row);
  return card;
}
async function loadApprovals(){
  let rows; try { rows = await api('GET', '/api/approvals?states=pending,running'); } catch(e) { return; }
  const box = $('approvals'); box.replaceChildren();
  if(!rows.length){ box.append(el('p', {className:'muted'}, 'Nothing waiting.')); return; }
  for(const a of rows) box.append(approvalCard(a));
  document.title = '(' + rows.length + ') CREDIT Studio';
}
$('newlink').onclick = async () => {
  try { $('link').textContent = (await api('POST', '/api/login-link')).url + '  (works once, for 10 minutes)'; }
  catch(e) { $('link').textContent = e.message; }
};
loadHosts(); load(); loadApprovals();
let timer = null;
const es = new EventSource('/events?types=run.added,run.updated,connection.changed,approval.requested,approval.decided,approval.finished');
es.onmessage = ev => { clearTimeout(timer); timer = setTimeout(() => { load(); loadHosts(); loadApprovals(); }, 300); };
</script></body></html>
"""
