"""The in-process SSH session owned by CREDIT Studio (CONTRACTS "inproc", DESIGN §10.2).

- ``InprocSSHTransport`` holds one ``asyncssh`` connection in memory and runs ``credit.remote`` verbs over it,
  with the same command line and sentinel framing as ``SSHTransport``. Nothing is written to disk except host keys
  in ``$CREDIT_MCP_HOME/known_hosts`` (0600). It never reads ``~/.ssh`` (no config, keys, agent or known_hosts).
- Logging in is keyboard-interactive only (password as a fallback), driven by a ``LoginSession`` state machine:
  the asyncssh client callbacks hand each challenge to the session and await the answers from the Connect dialog.
- Host keys are trust-on-first-use with explicit confirmation, asked *before* any credential is sent. A changed
  key fails closed.
- ``InprocTransport`` is what ``Service`` registers for an ``inproc`` host: it uses this process's session when
  there is one (or when this process is the studio), and otherwise delegates to the studio
  (``StudioDelegateTransport``).

Credentials are never logged, stored, echoed or put in an exception message. Responses are handed straight to
asyncssh and no reference is kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shlex
import socket
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import asyncssh

from ..models import ConnectionStatus
from ..service_api import ServiceError
from .settings import DEFAULT_PORT, HostProfile, credit_mcp_home, parse_target  # noqa: F401 (re-exported)
from .transport import Stream, Transport, TransportError, parse_response, parse_sentinel_line

log = logging.getLogger(__name__)

LOGIN_TTL_S = 300.0
KNOWN_HOSTS = "known_hosts"

Connector = Callable[[str, int, float], Awaitable[socket.socket]]
Resolver = Callable[[str, int], Awaitable[list[str]]]


def login_hint(host: str, studio_running: bool = True) -> str:
    """What the user does to log in: connect in the studio, or start one first when none is running. Telling a
    user with a running studio to run credit-studio starts a second one, which can only fail."""
    if studio_running:
        return f"Connect to {host} in CREDIT Studio (Connect, in its top bar)"
    return f"Open CREDIT Studio (run: credit-studio) and connect to {host}"


def host_id(host: str, port: int) -> str:
    return host if port == DEFAULT_PORT else f"[{host}]:{port}"


async def tcp_connect(host: str, port: int, timeout_s: float) -> socket.socket:
    """Open the TCP connection (bounded); the SSH handshake and login then run without a timeout of their own."""
    return await asyncio.wait_for(asyncio.to_thread(socket.create_connection, (host, port), timeout_s),
                                  timeout_s + 1)  # fmt: skip


async def resolve_all(host: str, port: int) -> list[str]:
    """Every address of ``host``, in resolver order, so a login can move past a node that refuses it."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(i[4][0]) for i in infos))


# ---------------------------------------------------------------------------
# known_hosts (ours, not ~/.ssh)
# ---------------------------------------------------------------------------


class KnownHosts:
    """``$CREDIT_MCP_HOME/known_hosts`` in OpenSSH format (plain host ids, one key per line), mode 0600."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)

    def _lines(self) -> list[str]:
        try:
            return self.path.read_text().splitlines()
        except FileNotFoundError:
            return []

    def lookup(self, hid: str) -> list[asyncssh.SSHKey]:
        keys = []
        for line in self._lines():
            parts = line.split()
            if len(parts) < 3 or line.lstrip().startswith("#"):
                continue
            if hid in parts[0].split(","):
                with contextlib.suppress(Exception):
                    keys.append(asyncssh.import_public_key(f"{parts[1]} {parts[2]}"))
        return keys

    def add(self, hid: str, key: asyncssh.SSHKey) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        entry = key.export_public_key("openssh").decode().split()
        lines = self._lines() + [f"{hid} {entry[0]} {entry[1]}"]
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


def key_info(key: asyncssh.SSHKey) -> dict[str, str]:
    return {"fingerprint": key.get_fingerprint("sha256"), "type": key.get_algorithm()}


# ---------------------------------------------------------------------------
# Login state machine (CONTRACTS "Logging in to an inproc host")
# ---------------------------------------------------------------------------


class _LoginAborted(Exception):
    """Raised inside an asyncssh callback to stop the login; ``connect`` re-raises it."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class LoginSession:
    """One login attempt: ``prompt`` → (answers) → … → ``connected`` | ``failed``; ``confirm_host_key`` first
    when the host key is new. Single use: it expires after ``ttl_s`` or its first failure.

    A ``fresh`` login is how a browser without a studio session logs in to the studio (CONTRACTS "Logging in to
    CREDIT Studio"): it always authenticates, even when the host is already connected, never trusts a new host key,
    and says in ``verified`` whether the person's credentials were asked for and accepted."""

    def __init__(self, transport: "InprocSSHTransport", ttl_s: float = LOGIN_TTL_S, fresh: bool = False):
        self.transport = transport
        self.fresh = fresh
        self.id = "login-" + secrets.token_urlsafe(12)
        self.deadline = time.monotonic() + ttl_s
        self.state = "connecting"  # internal; never returned while a call waits for the next visible state
        self.prompts: list[dict[str, Any]] = []
        self.instructions = ""
        self.host_key: dict[str, str] | None = None
        self.error: str | None = None
        self.pending_key: asyncssh.SSHKey | None = None
        self.changed_key: asyncssh.SSHKey | None = None
        self.key_trusted = False
        self.refused = 0  # addresses that refused before any prompt (then the next one was tried)
        self.prompted = False  # a credential prompt was shown (then a failure is the user's, not the node's)
        self._answer: asyncio.Future | None = None
        self._changed = asyncio.Event()
        self.task: asyncio.Task | None = None

    # ---- views ---------------------------------------------------------------
    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0

    @property
    def done(self) -> bool:
        return self.state in ("connected", "failed")

    def snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "login_id": self.id,
            "state": self.state,
            "prompts": [dict(p) for p in self.prompts] if self.state == "prompt" else [],
            "instructions": self.instructions if self.state == "prompt" else "",
            "host_key": dict(self.host_key) if self.state == "confirm_host_key" and self.host_key else None,
        }
        if self.state == "failed":
            out["error"] = self.error or "Login failed."
        if self.fresh and self.state == "connected":
            out["verified"] = self.prompted  # a server that let us in without asking proves nothing about the person
        return out

    # ---- transitions -----------------------------------------------------------
    def _show(self, state: str) -> None:
        self.state = state
        self._changed.set()

    def fail(self, message: str) -> None:
        self.error = message
        self.prompts = []
        self._show("failed")

    async def ask(self, state: str) -> Any:
        """Show ``state`` (prompts/host_key already set) and wait for the user's answer, until the deadline."""
        fut = asyncio.get_running_loop().create_future()
        self._answer = fut
        self.prompted = self.prompted or state == "prompt"
        self._show(state)
        try:
            return await asyncio.wait_for(fut, max(0.0, self.remaining()))
        except (asyncio.TimeoutError, TimeoutError):
            raise _LoginAborted("The login expired before it was completed; connect again.") from None
        finally:
            self._answer = None
            self.prompts = []

    def answer(self, value: Any) -> None:
        fut = self._answer
        if fut is None or fut.done():
            raise ServiceError("conflict", "This login is not waiting for an answer right now.")
        self._changed.clear()
        self.state = "connecting"
        fut.set_result(value)

    async def wait_visible(self) -> dict[str, Any]:
        """Wait until the login shows something to the user (or ends), then return the snapshot."""
        if self.state == "connecting":
            try:
                await asyncio.wait_for(self._changed.wait(), max(0.0, self.remaining()))
            except (asyncio.TimeoutError, TimeoutError):
                self.cancel("The login expired before it was completed; connect again.")
        return self.snapshot()

    def cancel(self, message: str) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
        if not self.done:
            self.fail(message)


class _Client(asyncssh.SSHClient):
    """asyncssh client callbacks → the LoginSession. Keyboard-interactive first, password as a fallback."""

    def __init__(self, transport: "InprocSSHTransport", session: LoginSession):
        self.transport = transport
        self.session = session
        self.conn: asyncssh.SSHClientConnection | None = None
        self._kbdint_used = False
        self._password_used = False

    def connection_made(self, conn: asyncssh.SSHClientConnection) -> None:
        self.conn = conn

    def connection_lost(self, exc: Exception | None) -> None:
        self.transport._on_lost(self.conn)

    def validate_host_public_key(self, host: str, addr: str, port: int, key: asyncssh.SSHKey) -> bool:
        stored = self.transport.known_hosts.lookup(self.transport.host_id)
        if stored:
            if key in stored:
                return True
            self.session.changed_key = key
            return False  # fail closed: asyncssh raises HostKeyNotVerifiable
        self.session.pending_key = key  # accepted provisionally; confirmed before any credential is sent
        return True

    async def confirm_host_key(self) -> None:
        s = self.session
        if s.pending_key is None or s.key_trusted:
            return
        if s.fresh:  # trusting a key changes what every later login accepts: only a studio session may do it
            raise _LoginAborted(f"This is the first connection to {self.transport.host}, so its host key isn't "
                                "trusted yet; nothing was sent. Log in to CREDIT Studio with the one-time link "
                                f"credit-studio printed, then Connect to {self.transport.host} there to check the key.")
        s.host_key = key_info(s.pending_key)
        trust = await s.ask("confirm_host_key")
        if trust is not True:
            raise _LoginAborted(f"The host key of {self.transport.host} was not trusted; nothing was sent.")
        self.transport.known_hosts.add(self.transport.host_id, s.pending_key)
        s.key_trusted = True

    async def kbdint_auth_requested(self) -> str | None:
        if self._kbdint_used:
            return None  # one attempt per login id (CONTRACTS "Logging in to an inproc host")
        self._kbdint_used = True
        await self.confirm_host_key()
        return ""

    def auth_banner_received(self, msg: str, lang: str) -> None:
        log.debug("auth banner from %s: %r", self.transport.host, msg[:2000])

    async def kbdint_challenge_received(self, name: str, instructions: str, lang: str,
                                        prompts: list[tuple[str, bool]]) -> list[str] | None:  # fmt: skip
        # Server text only (never the responses), and only at debug level (`credit-studio --ssh-debug`).
        log.debug("keyboard-interactive round from %s: name=%r instructions=%r prompts=%r",
                  self.transport.host, name, instructions, prompts)
        s = self.session
        text = "\n".join(t for t in (name, instructions) if t)
        if not prompts:  # informational round (e.g. a banner): remember it, show it with the next prompts
            s.instructions = text
            return []
        s.instructions = text or s.instructions
        s.prompts = [{"prompt": p, "echo": bool(e)} for p, e in prompts]
        responses = await s.ask("prompt")
        s.instructions = ""
        return responses

    async def password_auth_requested(self) -> str | None:
        if self._password_used:
            return None
        self._password_used = True
        await self.confirm_host_key()
        s = self.session
        s.prompts = [{"prompt": "Password: ", "echo": False}]
        responses = await s.ask("prompt")
        return responses[0]


async def _name_only(host: str, port: int) -> list[str]:
    return [host]


def _server_said(session: LoginSession, limit: int = 500) -> str:
    """Server text from a keyboard-interactive round that had no prompts and was never shown (credential-free)."""
    text = " ".join(session.instructions.split()).strip(" *")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _failure_message(transport: "InprocSSHTransport", session: LoginSession, e: BaseException) -> str:
    """A fixed, credential-free message for a failed login."""
    host = transport.host
    if isinstance(e, _LoginAborted):
        return e.message
    if isinstance(e, asyncssh.HostKeyNotVerifiable) or session.changed_key is not None:
        if session.changed_key is not None:
            fp = session.changed_key.get_fingerprint("sha256")
            return (f"The host key of {host} has CHANGED (it now presents {fp}), so the login was refused. This may "
                    f"be an attack, or the system was reinstalled. Check with your HPC center; if the change is "
                    f"expected, delete the {transport.host_id} line from {transport.known_hosts.path} and connect "
                    "again.")
        return f"The host key of {host} could not be verified."
    if isinstance(e, asyncssh.PermissionDenied):
        said = _server_said(session)
        if said:  # e.g. "This machine, crlogin1, is currently locked out to normal users."
            if session.refused:
                return (f"All {session.refused + 1} login nodes of {host} refused the login before asking for a "
                        f"password (maintenance?). The last one said: {said}")
            return f"{host} refused the login before asking for a password. The server said: {said}"
        return f"Authentication to {host} failed: wrong password or passcode, or the Duo request was denied."
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return f"Timed out connecting to {host}."
    if isinstance(e, socket.gaierror):
        return f"Cannot resolve {transport.target_host}."
    if isinstance(e, asyncssh.DisconnectError):
        return f"{host} closed the connection during login (SSH disconnect code {e.code})."
    if isinstance(e, OSError):
        return f"Cannot reach {transport.target_host}:{transport.port} ({e.strerror or type(e).__name__})."
    return f"Login to {host} failed ({type(e).__name__})."


# ---------------------------------------------------------------------------
# The session transport
# ---------------------------------------------------------------------------


class _SSHStream(Stream):
    def __init__(self, proc: asyncssh.SSHClientProcess, transport: "InprocSSHTransport",
                 conn: asyncssh.SSHClientConnection):  # fmt: skip
        self._proc = proc
        self._transport = transport
        self._conn = conn
        self._stderr: deque[str] = deque(maxlen=200)
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        with contextlib.suppress(Exception):
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                self._stderr.append(line.decode("utf-8", "replace").rstrip("\n"))

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    def _error(self, e: BaseException) -> TransportError:
        if self._transport._lost(self._conn):
            return TransportError("unreachable", f"The SSH connection to {self._transport.host} was lost.")
        return TransportError("crashed", f"follow stream failed: {type(e).__name__}")

    async def send(self, obj: dict[str, Any]) -> None:
        try:
            self._proc.stdin.write((json.dumps(obj) + "\n").encode())
            await self._proc.stdin.drain()
        except (asyncssh.Error, OSError, BrokenPipeError, ConnectionError) as e:
            raise self._error(e) from None

    async def readline(self) -> dict[str, Any] | None:
        while True:
            try:
                line = await self._proc.stdout.readline()
            except (asyncssh.Error, OSError, ConnectionError) as e:
                raise self._error(e) from None
            if not line:
                return None
            obj = parse_sentinel_line(line)
            if obj is not None:
                return obj

    async def close(self, timeout_s: float = 5.0) -> None:
        with contextlib.suppress(Exception):
            self._proc.stdin.write_eof()
        try:
            await asyncio.wait_for(self._proc.wait_closed(), timeout_s)
        except (asyncio.TimeoutError, TimeoutError, asyncssh.Error, OSError):
            self._proc.close()
        except asyncio.CancelledError:
            self._proc.close()
            self._stderr_task.cancel()
            raise
        self._proc.close()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self._stderr_task, 1)
        if not self._stderr_task.done():
            self._stderr_task.cancel()

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode


class InprocSSHTransport(Transport):
    """One in-memory asyncssh connection to ``profile.ssh`` (``user@host[:port]``)."""

    kind = "inproc"

    def __init__(
        self,
        profile: HostProfile,
        home: str | os.PathLike | None = None,
        connector: Connector | None = None,
        login_ttl_s: float = LOGIN_TTL_S,
        resolver: Resolver | None = None,
    ):
        super().__init__(profile)
        assert profile.ssh, "inproc needs `ssh: user@host`"
        self.home = credit_mcp_home(home)
        self.known_hosts = KnownHosts(self.home / KNOWN_HOSTS)
        self.user, self.target_host, self.port = parse_target(profile.ssh)
        self.host_id = host_id(self.target_host, self.port)
        self.connector: Connector = connector or tcp_connect
        # A custom connector (tests) gets the name itself; the real one gets each resolved address in turn.
        self.resolver: Resolver = resolver or (resolve_all if connector is None else _name_only)
        self.login_ttl_s = login_ttl_s
        self._conn: asyncssh.SSHClientConnection | None = None
        self._connected_at: float | None = None
        self._lost_note: str | None = None
        self._logins: dict[str, LoginSession] = {}

    # ---- session state -----------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._conn is not None

    def session_age_s(self) -> float | None:
        return time.monotonic() - self._connected_at if self._conn is not None and self._connected_at else None

    def login_hint(self) -> str:
        return login_hint(self.host)

    def _on_lost(self, conn: asyncssh.SSHClientConnection | None) -> None:
        if conn is not None and conn is self._conn:
            self._conn = None
            self._connected_at = None
            self._lost_note = "the SSH connection was lost"
            log.info("in-process SSH session to %s was lost", self.host)

    def _lost(self, conn: asyncssh.SSHClientConnection) -> bool:
        if self._conn is not conn:
            return True
        if conn.is_closed():
            self._on_lost(conn)
            return True
        return False

    def _no_session(self) -> TransportError:
        note = f" ({self._lost_note})" if self._lost_note else ""
        return TransportError("needs_login", f"No SSH session to {self.host}{note}. {self.login_hint()}.")

    # ---- login (CONTRACTS "Logging in to an inproc host") ------------------------------------------------------------
    async def begin_login(self, fresh: bool = False) -> dict[str, Any]:
        """Start a login. ``fresh``: see ``LoginSession``; it supersedes only other fresh logins, never the studio's
        own Connect."""
        for s in list(self._logins.values()):
            if s.fresh or not fresh:
                s.cancel("Superseded by a new login.")
                self._logins.pop(s.id, None)
        session = LoginSession(self, self.login_ttl_s, fresh=fresh)
        if self._conn is not None and not fresh:
            session.state = "connected"
            return session.snapshot()
        self._logins[session.id] = session
        session.task = asyncio.create_task(self._run_login(session), name=f"login:{self.host}")
        snap = await session.wait_visible()
        self._forget_if_done(session)
        return snap

    async def continue_login(self, login_id: str, responses: list[str] | None = None,
                             trust_host_key: bool = False, fresh: bool | None = None) -> dict[str, Any]:  # fmt: skip
        """Answer the current step. ``fresh`` (when given) must match the login's kind: a caller without a studio
        session can't continue the studio's own Connect."""
        session = self._logins.get(login_id)
        if session is not None and fresh is not None and session.fresh != fresh:
            session = None
        if session is not None and session.expired:
            session.cancel("The login expired before it was completed; connect again.")
            self._logins.pop(login_id, None)
            session = None
        if session is None:
            raise ServiceError("not_found", "Unknown or expired login id; start the login again.",
                               data={"host": self.host})  # fmt: skip
        if session.state == "prompt":
            if responses is None or not isinstance(responses, list) or not all(isinstance(r, str) for r in responses):
                raise ServiceError("bad_request", "This step needs `responses`: one string per prompt.")
            if len(responses) != len(session.prompts):
                raise ServiceError("bad_request", f"Expected {len(session.prompts)} responses, got {len(responses)}.")
            session.answer(list(responses))
            responses = None  # drop our reference; asyncssh has its own
        elif session.state == "confirm_host_key":
            session.answer(trust_host_key is True)
        else:
            raise ServiceError("conflict", "This login is still working on the previous step; wait for it.")
        snap = await session.wait_visible()
        self._forget_if_done(session)
        return snap

    def _forget_if_done(self, session: LoginSession) -> None:
        if session.done:
            self._logins.pop(session.id, None)

    async def _run_login(self, session: LoginSession) -> None:
        conn: asyncssh.SSHClientConnection | None = None
        client: _Client | None = None
        try:
            async def attempt(addr: str) -> asyncssh.SSHClientConnection:
                nonlocal client
                sock = await self.connector(addr, self.port, float(self.profile.connect_timeout_s))

                def factory() -> _Client:
                    nonlocal client
                    client = _Client(self, session)
                    return client

                c = await asyncssh.connect(
                    self.target_host, sock=sock, client_factory=factory, username=self.user or (),
                    config=None,                                  # never read ~/.ssh/config
                    known_hosts=self._trusted,                    # never read ~/.ssh/known_hosts
                    host_key_alias=self.host_id,
                    client_keys=None, agent_path=None, agent_identities=None,
                    public_key_auth=False, host_based_auth=False, gss_auth=False, gss_kex=False,
                    kbdint_auth=True, password_auth=True,
                    preferred_auth="keyboard-interactive,password",
                    agent_forwarding=False, x11_forwarding=False,
                    connect_timeout=None, login_timeout=max(1.0, session.remaining()),
                    keepalive_interval=15, keepalive_count_max=3,
                )  # fmt: skip
                assert client is not None
                await client.confirm_host_key()  # a server that needed no auth still gets its key confirmed
                return c

            addrs = await asyncio.wait_for(self.resolver(self.target_host, self.port),
                                           float(self.profile.connect_timeout_s))  # fmt: skip
            for i, addr in enumerate(addrs):
                last = i == len(addrs) - 1
                try:
                    conn = await asyncio.wait_for(attempt(addr), max(0.0, session.remaining()))
                    break
                except asyncssh.PermissionDenied:
                    # A node that refuses before asking for anything (e.g. "crlogin1 is currently locked out to
                    # normal users"): try the host's next address. Once a prompt was shown, a failure is final.
                    if last or session.prompted or not _server_said(session):
                        raise
                    log.info("%s at %s refused the login before any prompt; trying the next address", self.host,
                             addr)  # fmt: skip
                    session.instructions = ""
                    session.refused += 1
                except OSError:
                    if last:
                        raise
                    log.info("cannot reach %s at %s; trying the next address", self.host, addr)
        except asyncio.CancelledError:
            if not session.done:
                session.fail("The login was cancelled.")
            raise
        except Exception as e:  # every failure ends the login with a fixed, credential-free message
            msg = _failure_message(self, session, e)
            log.info("login to %s failed: %s", self.host, type(e).__name__)
            session.fail(msg)
            return
        if self._conn is not None:  # a concurrent login won; keep that one
            conn.close()
        else:
            self._conn = conn
            self._connected_at = time.monotonic()
            self._lost_note = None
            log.info("in-process SSH session to %s is up", self.host)
        session._show("connected")

    def _trusted(self, host: str, addr: str, port: int | None) -> tuple[list, list, list]:
        return self.known_hosts.lookup(self.host_id), [], []

    async def logout(self) -> None:
        for s in list(self._logins.values()):
            s.cancel("Logged out.")
        self._logins.clear()
        conn, self._conn = self._conn, None
        self._connected_at = None
        self._lost_note = None
        if conn is not None:
            conn.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.wait_closed(), 5)

    # ---- verbs -----------------------------------------------------------------------
    def remote_command(self, verb: str) -> str:
        """Exactly ``SSHTransport.remote_command``: every word shell-quoted, env via ``env K=V``."""
        words: list[str] = []
        if self.profile.env:
            words.append("env")
            words += [f"{k}={v}" for k, v in self.profile.env.items()]
        words += [self.profile.python, "-P", "-m", "credit.remote", verb]
        return " ".join(shlex.quote(w) for w in words)

    async def _open(self, verb: str) -> tuple[asyncssh.SSHClientConnection, asyncssh.SSHClientProcess]:
        conn = self._conn
        if conn is None:
            raise self._no_session()
        try:
            proc = await conn.create_process(self.remote_command(verb), encoding=None)
        except (asyncssh.Error, OSError, ConnectionError) as e:
            if self._lost(conn):
                raise TransportError("unreachable", f"The SSH connection to {self.host} was lost.") from None
            raise TransportError("unreachable", f"Cannot open a channel to {self.host} ({type(e).__name__}).") from None
        return conn, proc

    async def call(self, verb: str, request: dict[str, Any] | None, timeout_s: float = 60) -> dict[str, Any]:
        payload = json.dumps(request or {}).encode()
        proc: asyncssh.SSHClientProcess | None = None
        conn: asyncssh.SSHClientConnection | None = None

        async def run() -> tuple[bytes, bytes]:
            nonlocal proc, conn
            conn, proc = await self._open(verb)
            out, err = await proc.communicate(payload)
            return out or b"", err or b""

        try:
            stdout, stderr = await asyncio.wait_for(run(), timeout_s)
        except (asyncio.TimeoutError, TimeoutError):
            if proc is not None:
                proc.close()  # closes the channel; sshd hangs up the remote command
            raise TransportError("timeout", f"{verb} on {self.host} timed out after {timeout_s:.0f}s") from None
        except asyncio.CancelledError:
            if proc is not None:
                proc.close()
            raise
        except TransportError:
            raise
        except (asyncssh.Error, OSError, ConnectionError) as e:
            if conn is not None and self._lost(conn):
                raise TransportError("unreachable", f"The SSH connection to {self.host} was lost.") from None
            raise TransportError("crashed", f"{verb} on {self.host} failed ({type(e).__name__})") from None
        assert proc is not None and conn is not None
        if proc.exit_status is None and proc.exit_signal is None and self._lost(conn):
            raise TransportError("unreachable", f"The SSH connection to {self.host} was lost during {verb}.")
        err = stderr.decode("utf-8", "replace")
        obj = parse_response(stdout)
        if obj is None or "ok" not in obj:
            tail = "\n".join(err.strip().splitlines()[-15:])
            raise TransportError(
                "crashed",
                f"credit.remote {verb} on {self.host} exited {proc.returncode} without a response"
                + (f":\n{tail}" if tail else ""),
                stderr=err,
                returncode=proc.returncode,
            )
        return obj

    async def open_stream(self, verb: str) -> Stream:
        conn, proc = await self._open(verb)
        return _SSHStream(proc, self, conn)

    async def status(self) -> ConnectionStatus:
        if self._conn is not None and not self._lost(self._conn):
            who = f"{self.user}@{self.target_host}" if self.user else self.target_host
            return ConnectionStatus(host=self.host, state="connected", detail=f"in-process SSH session ({who})",
                                    master_age_s=self.session_age_s(), transport="inproc")  # type: ignore[call-arg]  # fmt: skip
        return needs_login_status(self.host, self._lost_note)


def needs_login_status(host: str, note: str | None = None, studio_running: bool = True) -> ConnectionStatus:
    hint = login_hint(host, studio_running)
    detail = f"{hint} ({note})" if note else hint
    return ConnectionStatus(host=host, state="needs_login", detail=detail, login_command=None, login_hint=hint,
                            transport="inproc")  # type: ignore[call-arg]  # fmt: skip


# ---------------------------------------------------------------------------
# What Service registers for an inproc host
# ---------------------------------------------------------------------------


class InprocTransport(Transport):
    """Routes an ``inproc`` host: this process's session when it has one or is the studio; else the studio."""

    kind = "inproc"

    def __init__(self, session: InprocSSHTransport, delegate: Transport, is_studio: Callable[[], bool]):
        super().__init__(session.profile)
        self.session = session
        self.delegate = delegate
        self.is_studio = is_studio

    def route(self) -> Transport:
        if self.session.connected or self.is_studio():
            return self.session
        return self.delegate

    def login_hint(self) -> str:
        return self.route().login_hint()

    async def call(self, verb: str, request: dict[str, Any] | None, timeout_s: float = 60) -> dict[str, Any]:
        return await self.route().call(verb, request, timeout_s=timeout_s)

    async def open_stream(self, verb: str) -> Stream:
        return await self.route().open_stream(verb)

    async def status(self) -> ConnectionStatus:
        return await self.route().status()
