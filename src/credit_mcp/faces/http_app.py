"""The local HTTP face for `credit-studio`: MCP over streamable HTTP, a JSON API, SSE, and a placeholder page.

Routes:
- `/mcp`        streamable HTTP MCP, from the same `build_server`
- `/api/*`      JSON endpoints mirroring `Service` (bodies and responses are the shared pydantic models)
- `/events`     SSE of `LocalEvent` JSON (`id: <seq>`), `Last-Event-ID` replay, `?runs=a,b&types=x,y&after=N`
- `/healthz`    liveness, no auth
- `/login?t=`   redeems a one-time login code (never the token), sets the `credit_studio` cookie, and moves on to
                `/` from a page of its own (a same-site navigation, so the SameSite=Strict cookie is sent)
- `/api/login-link`: POST, session only: a one-time login URL for another browser
- `/api/session`, `/api/session/{host}/login[/{login_id}]`: no auth. Whether this browser is logged in, and logging
                it in with an HPC login (password + Duo) instead of a link (CONTRACTS "Logging in to CREDIT Studio")
- `/`           the CREDIT Studio GUI (`static/gui/`, built from cmd/credit-gui) with a strict CSP, served without auth
                (it holds no data; it shows the login form when /api says 401); without a build, a placeholder page
                that says how to build it, for a session only
- `/assets/*`   the GUI's scripts, styles and fonts (static, no auth)
- `/api/hosts/{host}/login[/{login_id}]`, `/api/hosts/{host}/logout`: the in-process SSH login
  (CONTRACTS "Logging in to an inproc host")
- `/api/remote/{host}`: one credit.remote verb over the studio's session, for other credit-mcp
  processes (CONTRACTS "Delegation to the studio")

While serving, the app lifespan writes `$CREDIT_MCP_HOME/studio.json` (0600) so stdio `credit-mcp` processes can
find the studio, and removes it on shutdown.

Security (CONTRACTS "Authentication"): binds 127.0.0.1 by default; every request must carry a loopback `Host` with the
served port; requests with a foreign `Origin` are refused; everything except `/healthz`, `/login`, `/api/session*` and
the GUI's static files needs `Authorization: Bearer <token>` or the `credit_studio` cookie. The token is compared with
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
from typing import TYPE_CHECKING, Any, Literal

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

from credit_mcp.core.delegate import other_studio, remove_studio_info, write_studio_info
from credit_mcp.models import GUIDE_MAX_STEPS, EditOp, GuideStepIn, RunKind
from credit_mcp.service_api import ServiceError

from .mcp_server import _aclosing, build_server

if TYPE_CHECKING:
    from credit_mcp.core.service import Service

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
OPEN_PATHS = ("/healthz", "/login", "/", "/favicon.svg", "/api/session")
OPEN_PREFIXES = ("/assets/", "/api/session/")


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


class ActivityRequest(BaseModel):
    """An activity entry. The actor comes from the authentication, not the body (CONTRACTS "Activity log and focus")."""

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
    """JSON-ready data. Models serialize NaN/Inf as strings (CONTRACTS "Conventions"); other floats are sanitized the
    same way."""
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


def shown_host(bind_host: str) -> str:
    """The name in links people open. `localhost` for a loopback bind: the desktop app's Browser pane opens only
    localhost URLs, and a cookie set for one name isn't sent to another, so every link uses the same one."""
    return "localhost" if bind_host in ("127.0.0.1", "0.0.0.0", "::", "::1", "localhost") else bind_host


def link_url(port: int, bind_host: str) -> str:
    """The studio's URL for people (and the links Claude opens)."""
    host = shown_host(bind_host)
    return f"http://[{host}]:{port}" if ":" in host and not host.startswith("[") else f"http://{host}:{port}"


def studio_url(port: int, bind_host: str) -> str:
    """The URL other processes use (`studio.json`): an address, so no name lookup, and inside the sandbox's
    loopback rule."""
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
    and the cookie). Only a session may approve, log in, or change things; the kind is in ``request.state.auth``.
    ``open_paths`` / ``open_prefixes`` pass without either (with ``auth`` None)."""

    def __init__(self, app: ASGIApp, token: str, hosts: list[str], sessions: dict[str, float] | None = None,
                 open_paths: tuple[str, ...] = OPEN_PATHS, open_prefixes: tuple[str, ...] = OPEN_PREFIXES):  # fmt: skip
        self.app = app
        self.token = token.encode()
        self.hosts = set(hosts)
        self.origins = {f"http://{h}" for h in hosts}
        self.sessions = sessions if sessions is not None else {}  # session id -> expiry (time.time())
        self.open_paths = open_paths
        self.open_prefixes = open_prefixes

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
        path = scope["path"]
        if kind or path in self.open_paths or path.startswith(self.open_prefixes):
            scope.setdefault("state", {})["auth"] = kind
            await self.app(scope, receive, send)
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

    def __init__(self, service: Service, keepalive_s: float = 15.0, send_timeout_s: float = 30.0):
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


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------


def create_app(
    service: Service,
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

    `home` is where `studio.json` goes (default: the service's own `home`; a stand-in without one, like a test
    double, gets no discovery file). `gui_dir` holds the built GUI (default `GUI_DIR`); without an `index.html` there,
    `/` serves the placeholder page."""
    gui = Path(gui_dir) if gui_dir is not None else GUI_DIR
    gui_index = gui / "index.html"
    hosts = allowed_hosts(port, bind_host)
    url = studio_url(port, bind_host)
    link = link_url(port, bind_host)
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
        """Log something the person did in the browser (CONTRACTS "Activity log and focus"). Never fails the request it
        describes."""
        if getattr(r.state, "auth", None) != "session":
            return
        data = refs.pop("data", None)
        with contextlib.suppress(Exception):
            await s.record_activity("user", kind, text, data=data, **refs)

    def new_session(resp: Response) -> Response:
        sid = secrets.token_urlsafe(32)  # not the token: a session can approve, the token on disk can't (S4)
        sessions[sid] = time.time() + SESSION_TTL_S
        resp.set_cookie(COOKIE, sid, httponly=True, samesite="strict", path="/")
        return resp

    async def login_link(r: Request) -> Any:
        # A link makes a new browser session, which can approve: the token must never get one (S4 review 1.1).
        session_only(r, "A login link for another browser")
        return {"url": f"{link}/login?t={login_codes.issue()}", "expires_in_s": login_codes.ttl_s}

    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True})

    async def login(request: Request) -> Response:
        if not login_codes.redeem(request.query_params.get("t")):
            return PlainTextResponse("This login link is invalid, used or expired. Press Enter in the terminal "
                                     "where credit-studio runs for a new one.", status_code=401)
        return new_session(HTMLResponse(LOGGED_IN_HTML, headers=LOGGED_IN_HEADERS))

    # ---- logging in with an HPC login (CONTRACTS "Logging in to CREDIT Studio") ----------------------------
    # No auth: this is how a browser without a session gets one. Only a person can finish it: the host must ask for
    # and accept their credentials (password + Duo) in this very login (`verified`), so neither the token on disk nor
    # a host session that is already up is enough. A first-seen host key is refused (trusting one needs a session).
    async def session_info(r: Request) -> Any:
        return {"logged_in": getattr(r.state, "auth", None) == "session",
                "hosts": [h.name for h in s.hosts() if h.transport == "inproc"]}

    async def session_login_begin(r: Request) -> Any:
        return await session_step(r.path_params["host"], await s.begin_login(r.path_params["host"], fresh=True))

    async def session_login_continue(r: Request) -> Any:
        responses, _ = await _login_body(r)
        host = r.path_params["host"]
        try:
            res = await s.continue_login(host, r.path_params["login_id"], responses=responses, fresh=True)
        finally:
            responses = None
        return await session_step(host, res)

    async def session_step(host: str, res: dict[str, Any]) -> Any:
        """Any step may be the last (a server that asks nothing connects at once): only a verified one logs in."""
        if res.get("state") != "connected":
            return _session_step(res)
        if not res.get("verified"):
            return _session_step({**res, "state": "failed",
                                  "error": f"{host} let us in without asking for a password, so this can't log you "
                                           "in to CREDIT Studio. Use the one-time link credit-studio printed."})
        resp = new_session(_ok(_session_step(res)))
        with contextlib.suppress(Exception):
            await s.record_activity("user", "studio.login", f"Logged in to CREDIT Studio with {host}", host=host)
        return resp

    async def index(request: Request) -> Response:
        if gui_index.is_file():
            return FileResponse(gui_index, media_type="text/html; charset=utf-8", headers=GUI_HEADERS)
        if getattr(request.state, "auth", None) is None:  # say what to do, in words (credit-gui DESIGN §5.13)
            return PlainTextResponse(NOT_LOGGED_IN, status_code=401)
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

    async def examples(r: Request) -> Any:
        return await s.list_examples(r.query_params.get("host"))

    async def runs(r: Request) -> Any:
        q = r.query_params
        return await s.list_runs(host=q.get("host"), states=_csv(q.get("states")),
                                 max_age_s=_float(q.get("max_age_s"), 300))

    async def experiments(r: Request) -> Any:
        q = r.query_params
        return await s.list_experiments(host=q.get("host"), max_age_s=_float(q.get("max_age_s"), 300))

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

    # ---- in-process SSH login and delegation (CONTRACTS "inproc") ------------------------------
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

    # ---- Claude's guide (CONTRACTS "Guides") -------------------------------------------------------------------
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

    # ---- the bridge between agents and the GUI (CONTRACTS "Activity log and focus") ----------------------------------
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
        Route("/api/examples", E(examples)),
        Route("/api/runs", E(runs)),
        Route("/api/experiments", E(experiments)),
        Route("/api/runs/{run_id}", E(run)),
        Route("/api/runs/{run_id}/metrics", E(metrics)),
        Route("/api/runs/{run_id}/events", E(run_events)),
        Route("/api/runs/{run_id}/logs", E(logs)),
        Route("/api/runs/{run_id}/outputs", E(outputs)),
        Route("/api/runs/{run_id}/diagnosis", E(diagnosis)),
        Route("/api/runs/{run_id}/cancel", E(cancel), methods=["POST"]),
        Route("/api/runs/{run_id}/resume", E(resume), methods=["POST"]),
        Route("/api/plans", E(plan), methods=["POST"]),
        Route("/api/plans/{plan_id}/start", E(start), methods=["POST"]),
        Route("/api/configs", E(config_read)),
        Route("/api/configs/check", E(config_check), methods=["POST"]),
        Route("/api/configs/edit", E(config_edit), methods=["POST"]),
        Route("/api/configs/copy-template", E(config_copy), methods=["POST"]),
        Route("/api/configs/convert", E(config_convert), methods=["POST"]),
        Route("/api/files", E(files)),
        Route("/api/file", E(file)),
        Route("/api/hosts/{host}/login", E(login_begin), methods=["POST"]),
        Route("/api/hosts/{host}/login/{login_id}", E(login_continue), methods=["POST"]),
        Route("/api/hosts/{host}/logout", E(logout), methods=["POST"]),
        Route("/api/remote/{host}", E(remote), methods=["POST"]),
        Route("/api/login-link", E(login_link), methods=["POST"]),
        Route("/api/session", E(session_info)),
        Route("/api/session/{host}/login", E(session_login_begin), methods=["POST"]),
        Route("/api/session/{host}/login/{login_id}", E(session_login_continue), methods=["POST"]),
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
        # uvicorn runs this before it binds the port: a second studio must not take over (or, failing to bind,
        # delete) the running one's studio.json, which is how Claude's credit-mcp finds it.
        running = other_studio(studio_home) if studio_home is not None else None
        if running is not None:
            raise RuntimeError(f"CREDIT Studio is already running (pid {running['pid']}, {running['url']})")
        mark = getattr(service, "set_studio", None)
        if callable(mark):
            mark(link)  # before start(): the studio takes ownership from an earlier stdio credit-mcp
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


SHUTDOWN_GRACE_S = 3.0
KEEP_ALIVE_S = 3600  # loopback-only, a handful of clients: idle connections cost nothing


def _session_step(res: dict[str, Any]) -> dict[str, Any]:
    """A fresh login's step for a caller that may have no session: no `verified` (the cookie says it), and never a
    host key to confirm (fresh logins refuse new keys before showing one)."""
    return {k: v for k, v in res.items() if k != "verified"}


def studio_server(app: Starlette, host: str = "127.0.0.1", port: int = 8765) -> Any:
    """The uvicorn server `credit-studio` runs `app` with.

    On Ctrl-C uvicorn waits for open responses before it runs the app's shutdown (which removes studio.json and
    ends the SSH session). `/events`, MCP's streams and the studio's own follow streams never end by themselves, so
    without a limit it would wait forever; after `SHUTDOWN_GRACE_S` it cancels them.

    It also resets the connections still open when shutdown starts instead of closing them first: a server-side
    close leaves the port in TIME_WAIT for ~30 s, and anything that checks the port with a plain bind (the desktop
    app's preview does, then moves the studio to another port that credit-mcp can't reach) sees it as taken. For
    the same reason idle keep-alive connections are left for the client to close (`KEEP_ALIVE_S`) rather than
    closed by the studio after uvicorn's default 5 s: the desktop app never closes its end of those, which left the
    port half-closed (FIN_WAIT_2) after the studio exited."""
    import socket
    import struct

    import uvicorn

    class StudioServer(uvicorn.Server):
        async def shutdown(self, sockets: Any = None) -> None:
            for conn in list(self.server_state.connections):
                sock = getattr(conn, "transport", None) and conn.transport.get_extra_info("socket")
                if sock is not None:
                    with contextlib.suppress(OSError):  # linger 0: close() sends RST, so no TIME_WAIT
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            await super().shutdown(sockets)

    # access_log off: the /login URL carries a login code, which must never be logged.
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False,
                            timeout_keep_alive=KEEP_ALIVE_S, timeout_graceful_shutdown=SHUTDOWN_GRACE_S)  # fmt: skip
    return StudioServer(config)


INDEX_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark"><title>CREDIT Studio</title></head>
<body style="margin:0;padding:16px;font:14px/1.4 system-ui,sans-serif">
<h1>CREDIT Studio</h1>
<p>The GUI isn't built. Run <code>npm run build</code> in <code>cmd/credit-gui</code>, then reload this page.</p>
<p>Another browser? <button type="button" id="newlink">Make a one-time login link</button> <code id="link"></code></p>
<script>
document.getElementById('newlink').onclick = async () => {
  const out = document.getElementById('link');
  try {
    const r = await fetch('/api/login-link', {method: 'POST', credentials: 'same-origin'}), d = await r.json();
    out.textContent = r.ok ? d.url + '  (works once, for 10 minutes)' : (d.error || {}).message || 'HTTP ' + r.status;
  } catch(e) { out.textContent = e.message; }
};
</script></body></html>
"""
