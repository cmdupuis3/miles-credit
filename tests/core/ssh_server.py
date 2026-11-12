"""An in-memory SSH server for the inproc tests: ``socket.socketpair()`` + ``asyncssh.run_server(sock=…)``.

- Keyboard-interactive auth: a password prompt, then a second "Duo" prompt (answer ``1``).
- Exec requests run the command locally (the real ``credit.remote`` when the profile env points at miles-credit),
  unless a stub is registered for the verb (the last word of the command line).
- No TCP port is bound.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncssh

REPO = Path(__file__).resolve().parents[3] / "miles-credit"
PASSWORD = "correct horse battery staple 7Q!"
DUO = "1"

Stub = Callable[["SSHTestServer", asyncssh.SSHServerProcess], Awaitable[None]]


def remote_env(home: Path) -> dict[str, str]:
    return {"HOME": str(home), "CREDIT_HOME": str(home / ".credit"), "CREDIT_REMOTE_ALLOW": str(home),
            "PYTHONPATH": str(REPO)}  # fmt: skip


def remote_importable() -> bool:
    import subprocess

    if not (REPO / "credit" / "remote").exists() and not (REPO / "credit" / "remote.py").exists():
        return False
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    r = subprocess.run([sys.executable, "-P", "-c", "import credit.remote"], env=env, capture_output=True, timeout=60)
    return r.returncode == 0


class _Server(asyncssh.SSHServer):
    def __init__(self, owner: "SSHTestServer"):
        self.owner = owner
        self.stage = 0
        self.locked = owner.locked_out or 0 < owner.connects <= owner.locked_connects

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self.owner.conns.append(conn)

    def begin_auth(self, username: str) -> bool:
        self.owner.usernames.append(username)
        return not self.owner.no_auth

    def password_auth_supported(self) -> bool:
        return self.owner.password_only

    def validate_password(self, username: str, password: str) -> bool:
        return password == self.owner.password

    def kbdint_auth_supported(self) -> bool:
        return not self.owner.password_only

    def get_kbdint_challenge(self, username: str, lang: str, submethods: str):
        self.stage = 0
        if self.locked:  # NCAR during maintenance: one info-only round, then failure
            self.stage = -1
            return ("", "\n ** This machine, crlogin1, is currently locked out to normal users. **", "", [])
        return ("", "", "", [("Password: ", False)])

    def validate_kbdint_response(self, username: str, responses: list[str]):
        if self.stage == -1:
            return False
        if self.stage == 0:
            if responses != [self.owner.password]:
                return False
            self.stage = 1
            return ("Duo two-factor login for " + username, "Enter a passcode or select one of the options:\n 1. Duo Push",
                    "", [("Passcode or option (1-1): ", True)])  # fmt: skip
        return responses == [self.owner.duo]


class SSHTestServer:
    def __init__(self, password: str = PASSWORD, duo: str = DUO, password_only: bool = False):
        self.no_auth = False  # let anyone in without asking (begin_auth False)
        self.locked_out = False
        self.locked_connects = 0  # the first N connections land on a locked node
        self.password = password
        self.duo = duo
        self.password_only = password_only
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        self.stubs: dict[str, Stub] = {}
        self.conns: list[asyncssh.SSHServerConnection] = []
        self.usernames: list[str] = []
        self.commands: list[str] = []
        self.channel_closed = asyncio.Event()
        self.connects = 0
        self._tasks: list[asyncio.Task] = []

    @property
    def fingerprint(self) -> str:
        return self.key.get_fingerprint("sha256")

    def rotate_key(self) -> None:
        self.key = asyncssh.generate_private_key("ssh-ed25519")

    async def connector(self, host: str, port: int, timeout_s: float) -> socket.socket:
        self.connects += 1
        a, b = socket.socketpair()
        t = asyncio.ensure_future(asyncssh.run_server(a, server_factory=lambda: _Server(self),
                                                      server_host_keys=[self.key], process_factory=self._process))
        t.add_done_callback(lambda t: t.cancelled() or t.exception())  # login failures are expected
        self._tasks.append(t)
        return b

    def drop(self) -> None:
        for c in self.conns:
            c.abort()

    async def close(self) -> None:
        for c in self.conns:
            c.close()
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(BaseException):
                await t

    async def _process(self, process: asyncssh.SSHServerProcess) -> None:
        cmd = process.command or ""
        self.commands.append(cmd)
        verb = cmd.split()[-1] if cmd.split() else ""
        stub = self.stubs.get(verb)
        try:
            if stub is not None:
                await stub(self, process)
            else:
                await self._run_local(process, cmd)
        finally:
            process.close()

    async def _run_local(self, process: asyncssh.SSHServerProcess, cmd: str) -> None:
        lp = await asyncio.create_subprocess_shell(cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE, start_new_session=True)

        async def pump_in() -> None:
            try:
                while True:
                    data = await process.stdin.read(65536)
                    if not data:
                        break
                    lp.stdin.write(data if isinstance(data, bytes) else data.encode())
                    await lp.stdin.drain()
            except Exception:
                pass
            finally:
                with contextlib.suppress(Exception):
                    lp.stdin.close()

        async def pump_out(src: asyncio.StreamReader, dst: asyncssh.SSHWriter) -> None:
            while True:
                data = await src.read(65536)
                if not data:
                    break
                dst.write(data.decode("utf-8", "replace") if process.channel.get_encoding()[0] else data)

        tin = asyncio.ensure_future(pump_in())
        try:
            await asyncio.gather(pump_out(lp.stdout, process.stdout), pump_out(lp.stderr, process.stderr))
            rc = await lp.wait()
        finally:
            tin.cancel()
            if lp.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    lp.kill()
        process.exit(rc)


# ---- stubs ---------------------------------------------------------------------------


async def stub_sleepy(server: SSHTestServer, process: asyncssh.SSHServerProcess) -> None:
    """Never answers; records when the client closes the channel."""
    try:
        while await process.stdin.read(1024):
            pass
        await process.channel.wait_closed()  # stdin EOF is normal (the request was sent); wait for the hang-up
    except Exception:
        pass
    server.channel_closed.set()


async def stub_drop(server: SSHTestServer, process: asyncssh.SSHServerProcess) -> None:
    """Writes half a response, then kills the whole connection (a network drop)."""
    process.stdout.write("partial output\n")
    await asyncio.sleep(0.05)
    process.channel.get_connection().abort()


async def stub_echo_follow(server: SSHTestServer, process: asyncssh.SSHServerProcess) -> None:
    """A follow-shaped stream: a hello frame, then one frame per control line, until EOF."""
    import json

    def frame(obj: dict) -> str:
        return "noise from .bashrc\n\x1eCREDIT\x1e" + json.dumps(obj) + "\n"

    process.stdout.write(frame({"type": "hello", "protocol": 1}))
    n = 0
    while True:
        line = await process.stdin.readline()
        if not line:
            break
        n += 1
        process.stdout.write(frame({"type": "frame", "n": n, "got": json.loads(line)}))
    process.exit(0)
