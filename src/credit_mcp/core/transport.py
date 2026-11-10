"""Transports: how core runs ``<python> -m credit.remote <verb>`` on a host (CONTRACTS "Transports";
remote-protocol.md "Invoking credit.remote").

Two kinds of call:

- one-shot verbs: JSON request on stdin, one JSON response object on stdout (``Transport.call``)
- the streaming ``follow`` verb: a long-lived process with newline-delimited JSON both ways
  (``Transport.open_stream``)

Failures that are about reaching the host rather than about the verb raise ``TransportError`` with
``kind`` one of ``needs_login``, ``unreachable``, ``timeout`` or ``crashed``. ``remote.py`` maps those
to ``ServiceError`` codes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
from abc import ABC, abstractmethod
from collections import deque
from pathlib import Path
from typing import Any

from ..models import ConnectionStatus
from .settings import HostProfile

STREAM_LIMIT = 64 * 1024 * 1024  # max bytes in one frame line


class TransportError(Exception):
    def __init__(self, kind: str, message: str, stderr: str = "", returncode: int | None = None):
        super().__init__(message)
        self.kind = kind  # needs_login | unreachable | timeout | crashed
        self.message = message
        self.stderr = stderr
        self.returncode = returncode


SENTINEL = "\x1eCREDIT\x1e"


def parse_sentinel_line(line: bytes | str) -> dict[str, Any] | None:
    """Parse one ``\\x1eCREDIT\\x1e<json>`` line, else None (remote-protocol.md "Invoking credit.remote")."""
    text = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
    i = text.find(SENTINEL)
    if i < 0:
        return None
    try:
        obj = json.loads(text[i + len(SENTINEL) :].strip())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_response(stdout: bytes | str) -> dict[str, Any] | None:
    """The last sentinel line of ``stdout``; all other output (``.bashrc`` noise, prints) is ignored."""
    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout
    for line in reversed(text.split("\n")):  # not splitlines(): it splits on \x1e too
        obj = parse_sentinel_line(line)
        if obj is not None:
            return obj
    return None


async def run_short(argv: list[str], timeout_s: float) -> tuple[int | None, bytes, bytes]:
    """Run a short helper command (``ssh -G``, ``ssh -O check``, ``ps``); kill its process group on timeout."""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except (asyncio.TimeoutError, TimeoutError, asyncio.CancelledError):
        await kill_tree(proc)
        raise
    return proc.returncode, out, err


async def kill_tree(proc: asyncio.subprocess.Process, wait_s: float = 5.0) -> None:
    """SIGKILL the child's whole process group (children start in their own session), then wait, bounded.

    Killing only the direct child is not enough: an ``ssh`` with a ProxyCommand (or a shell) leaves grandchildren
    holding the pipes, and ``communicate()`` would wait on them forever while holding the site sync lock.
    """
    if proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
    for pipe in (proc.stdin,):
        if pipe is not None:
            with contextlib.suppress(Exception):
                pipe.close()
    with contextlib.suppress(BaseException):
        await asyncio.wait_for(proc.wait(), wait_s)


class Stream(ABC):
    """A long-lived streaming verb process (``follow``)."""

    @abstractmethod
    async def send(self, obj: dict[str, Any]) -> None: ...

    @abstractmethod
    async def readline(self) -> dict[str, Any] | None:
        """The next frame, or None at EOF. Non-JSON lines are skipped."""

    @abstractmethod
    async def close(self, timeout_s: float = 5.0) -> None:
        """Close stdin (the verb exits on EOF); kill if it hasn't exited after ``timeout_s``."""

    @property
    @abstractmethod
    def returncode(self) -> int | None: ...

    def stderr_tail(self) -> str:
        return ""


class Transport(ABC):
    kind: str = "local"

    def __init__(self, profile: HostProfile):
        self.profile = profile

    @property
    def host(self) -> str:
        return self.profile.name

    @abstractmethod
    async def call(self, verb: str, request: dict[str, Any] | None, timeout_s: float = 60) -> dict[str, Any]:
        """Run a one-shot verb and return the raw response object (``{"ok": ..., ...}``)."""

    @abstractmethod
    async def open_stream(self, verb: str) -> Stream: ...

    @abstractmethod
    async def status(self) -> ConnectionStatus:
        """Cheap connection check (no Python start on the host when avoidable)."""

    def login_command(self) -> str | None:
        return None

    def login_hint(self) -> str | None:
        """For hosts without a terminal login command (``inproc``): what the user should do instead."""
        return None

    def classify_failure(self, returncode: int | None, stderr: str) -> TransportError | None:
        return None


# ---------------------------------------------------------------------------
# Subprocess plumbing shared by local and ssh
# ---------------------------------------------------------------------------


class _ProcStream(Stream):
    def __init__(self, proc: asyncio.subprocess.Process, transport: "_SubprocessTransport"):
        self._proc = proc
        self._transport = transport
        self._stderr: deque[str] = deque(maxlen=200)
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        assert self._proc.stderr is not None
        with contextlib.suppress(Exception):
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                self._stderr.append(line.decode("utf-8", "replace").rstrip("\n"))

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    async def send(self, obj: dict[str, Any]) -> None:
        if self._proc.stdin is None or self._proc.stdin.is_closing():
            raise TransportError("crashed", "stream stdin is closed")
        self._proc.stdin.write((json.dumps(obj) + "\n").encode())
        try:
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            raise TransportError("crashed", f"stream closed: {e}") from e

    async def readline(self) -> dict[str, Any] | None:
        assert self._proc.stdout is not None
        while True:
            try:
                line = await self._proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError) as e:
                raise TransportError("crashed", f"frame too large: {e}") from e
            if not line:
                return None
            obj = parse_sentinel_line(line)
            if obj is not None:
                return obj

    async def close(self, timeout_s: float = 5.0) -> None:
        if self._proc.stdin is not None and not self._proc.stdin.is_closing():
            with contextlib.suppress(Exception):
                self._proc.stdin.close()
        try:
            await asyncio.wait_for(self._proc.wait(), timeout_s)
        except (asyncio.TimeoutError, TimeoutError):
            await kill_tree(self._proc)
        except asyncio.CancelledError:
            await kill_tree(self._proc)
            if not self._stderr_task.done():
                self._stderr_task.cancel()
            raise
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self._stderr_task, 1)
        if not self._stderr_task.done():
            self._stderr_task.cancel()

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    def failure(self) -> TransportError | None:
        return self._transport.classify_failure(self._proc.returncode, self.stderr_tail())


class _SubprocessTransport(Transport):
    @abstractmethod
    def argv(self, verb: str) -> list[str]: ...

    def env(self) -> dict[str, str] | None:
        return None

    async def prepare(self) -> None:
        """Resolve anything argv() needs (e.g. the SSH ControlPath)."""

    async def _spawn(self, verb: str) -> asyncio.subprocess.Process:
        await self.prepare()
        argv = self.argv(verb)
        try:
            return await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self.env(),
                limit=STREAM_LIMIT,
                start_new_session=True,
            )
        except FileNotFoundError as e:
            raise TransportError("unreachable", f"cannot run {argv[0]!r}: {e}") from e
        except OSError as e:
            raise TransportError("crashed", f"cannot start {argv[0]!r}: {e}") from e

    async def call(self, verb: str, request: dict[str, Any] | None, timeout_s: float = 60) -> dict[str, Any]:
        proc = await self._spawn(verb)
        payload = json.dumps(request or {}).encode()
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(payload), timeout_s)
        except (asyncio.TimeoutError, TimeoutError):
            await kill_tree(proc)
            raise TransportError("timeout", f"{verb} on {self.host} timed out after {timeout_s:.0f}s")
        except asyncio.CancelledError:
            await kill_tree(proc)
            raise
        err = stderr.decode("utf-8", "replace")
        failure = self.classify_failure(proc.returncode, err)
        if failure is not None:
            raise failure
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
        proc = await self._spawn(verb)
        return _ProcStream(proc, self)


class LocalTransport(_SubprocessTransport):
    """Runs the verb as a local subprocess (the service runs on the HPC host, or tests)."""

    kind = "local"

    def argv(self, verb: str) -> list[str]:
        return [self.profile.python, "-P", "-m", "credit.remote", verb]

    def env(self) -> dict[str, str] | None:
        env = dict(os.environ)
        env.update(self.profile.env)
        return env

    async def status(self) -> ConnectionStatus:
        py = self.profile.python
        ok = os.path.isabs(py) and os.access(py, os.X_OK) or shutil.which(py) is not None
        if not ok:
            return ConnectionStatus(host=self.host, state="unreachable", detail=f"python not found: {py}")
        return ConnectionStatus(host=self.host, state="local", detail="local transport")


# ---------------------------------------------------------------------------
# SSH
# ---------------------------------------------------------------------------

_NEEDS_LOGIN = re.compile(
    r"Permission denied|Authentication failed|Too many authentication failures|"
    r"Host key verification failed|keyboard-interactive|No more authentication methods",
    re.I,
)


def default_control_dir() -> Path:
    return Path(f"/tmp/credit-mcp-{os.getuid()}")


class SSHTransport(_SubprocessTransport):
    """``ssh -T`` reusing a ControlMaster, BatchMode (never prompts). CONTRACTS "ssh (OpenSSH)":

    - ControlPath: the user's own (``controlpath`` from ``ssh -G <alias>``) when set and not ``none``, else
      ``/tmp/credit-mcp-<uid>/%C`` (dir mode 0700; macOS caps socket paths at 104 bytes).
    - Verbs use ``ControlMaster=no`` + ``BatchMode=yes``: they ride an existing master, or key-based auth, and fail
      fast otherwise. Only ``login_command`` opens a master (``ControlMaster=yes -fN``).
    """

    kind = "ssh"

    def __init__(
        self,
        profile: HostProfile,
        home: str | os.PathLike | None = None,
        ssh_bin: str = "ssh",
        control_dir: str | os.PathLike | None = None,
    ):
        super().__init__(profile)
        self.home = Path(home) if home is not None else None
        self.ssh_bin = ssh_bin
        self.control_dir = Path(control_dir) if control_dir is not None else default_control_dir()
        self._control_path: str | None = None

    async def prepare(self) -> None:
        if self._control_path is None:
            self._control_path = await self.resolve_control_path()

    async def resolve_control_path(self) -> str:
        assert self.profile.ssh
        user_cp = None
        try:
            _, out, _ = await run_short([self.ssh_bin, "-G", self.profile.ssh], 10)
            for line in out.decode("utf-8", "replace").splitlines():
                k, _, v = line.strip().partition(" ")
                if k.lower() == "controlpath":
                    user_cp = v.strip()
        except Exception:
            user_cp = None
        if user_cp and user_cp.lower() != "none":
            return user_cp
        d = self.control_dir
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(d, 0o700)
        return str(d / "%C")

    @property
    def control_path(self) -> str:
        return self._control_path or str(self.control_dir / "%C")

    def ssh_options(self) -> list[str]:
        opts = [
            "-o", "BatchMode=yes",
            "-o", "ControlMaster=no",
            "-o", f"ControlPath={self.control_path}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
        ]  # fmt: skip
        if self.profile.connect_timeout_s:
            opts += ["-o", f"ConnectTimeout={int(self.profile.connect_timeout_s)}"]
        return opts

    def remote_command(self, verb: str) -> str:
        """The remote command line; every word is shell-quoted (the remote login shell re-parses it)."""
        words: list[str] = []
        if self.profile.env:
            words.append("env")
            words += [f"{k}={v}" for k, v in self.profile.env.items()]
        words += [self.profile.python, "-P", "-m", "credit.remote", verb]
        return " ".join(shlex.quote(w) for w in words)

    def argv(self, verb: str) -> list[str]:
        assert self.profile.ssh
        return [self.ssh_bin, "-T", *self.ssh_options(), self.profile.ssh, self.remote_command(verb)]

    def login_command(self) -> str:
        assert self.profile.ssh
        parts = [
            "ssh",
            "-o", "ControlMaster=yes",
            "-o", f"ControlPath={self.control_path}",
            "-o", f"ControlPersist={self.profile.control_persist}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-fN", self.profile.ssh,
        ]  # fmt: skip
        return " ".join(shlex.quote(p) for p in parts)

    def classify_failure(self, returncode: int | None, stderr: str) -> TransportError | None:
        if returncode != 255:
            return None
        tail = "\n".join(stderr.strip().splitlines()[-5:])
        if _NEEDS_LOGIN.search(stderr):
            return TransportError(
                "needs_login",
                f"No live SSH session to {self.host}, and key-based login failed. Log in from a terminal: "
                f"{self.login_command()}",
                stderr=stderr,
                returncode=returncode,
            )
        return TransportError(
            "unreachable", f"Cannot reach {self.host}: {tail or 'ssh exited 255'}", stderr=stderr, returncode=255
        )

    async def check_master(self, timeout_s: float = 10) -> tuple[bool, str, int | None]:
        """``ssh -O check``: (running, message, master pid)."""
        assert self.profile.ssh
        await self.prepare()
        argv = [self.ssh_bin, "-O", "check", "-o", f"ControlPath={self.control_path}", self.profile.ssh]
        try:
            rc, out, err = await run_short(argv, timeout_s)
        except (asyncio.TimeoutError, TimeoutError):
            return False, "ssh -O check timed out", None
        except OSError as e:
            return False, f"cannot run ssh: {e}", None
        msg = (err or out).decode("utf-8", "replace").strip()
        m = re.search(r"pid=(\d+)", msg)
        return rc == 0, msg, int(m.group(1)) if m else None

    async def master_age_s(self, pid: int | None) -> float | None:
        if not pid:
            return None
        try:
            _, out, _ = await run_short(["ps", "-o", "etime=", "-p", str(pid)], 5)
        except Exception:
            return None
        from .timeutil import parse_hms

        return parse_hms(out.decode().strip())

    async def status(self) -> ConnectionStatus:
        running, msg, pid = await self.check_master()
        if running:
            return ConnectionStatus(
                host=self.host, state="connected", detail=msg or "master running", master_age_s=await self.master_age_s(pid)
            )
        # No master: key-based auth may still work (BatchMode fails fast if it doesn't).
        try:
            resp = await self.call("hello", {}, timeout_s=self.profile.connect_timeout_s + 30)
        except TransportError as e:
            state = "needs_login" if e.kind == "needs_login" else "unreachable"
            return ConnectionStatus(
                host=self.host,
                state=state,
                detail=e.message,
                login_command=self.login_command() if state == "needs_login" else None,
            )
        status = ConnectionStatus(host=self.host, state="connected", detail="key-based login")
        if resp.get("ok"):
            status.remote = resp.get("result")
        return status


def make_transport(profile: HostProfile, home: str | os.PathLike | None = None) -> Transport:
    if profile.transport == "ssh":
        return SSHTransport(profile, home)
    return LocalTransport(profile)
