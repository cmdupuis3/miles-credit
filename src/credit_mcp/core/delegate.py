"""Delegation to CREDIT Studio (CONTRACTS "Delegation to the studio").

- ``studio.json`` in ``$CREDIT_MCP_HOME`` (0600) names the running studio: ``{"url", "pid", "started"}``. The studio
  writes it while serving and removes it on exit.
- ``StudioDelegateTransport`` is how a process that is not the studio reaches an ``inproc`` host: it POSTs each
  one-shot verb to ``/api/remote/{host}`` with the bearer token and returns the remote response unchanged. It never
  opens SSH itself. With no live studio, every call is ``needs_login`` with the ``login_hint``.
- ``follow`` is not delegated (only the owner follows, CONTRACTS "Processes and ownership").
- ``StudioEndpoint`` is the one way any non-studio process reaches the studio's HTTP API (this transport, and
  ``core.studio.StudioClient`` for approvals, activity and the guide): ``studio.json`` + the bearer token, one client.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..models import ConnectionStatus
from .settings import HostProfile, Settings, credit_mcp_home
from .timeutil import iso, utcnow
from .transport import Stream, Transport, TransportError

STUDIO_FILE = "studio.json"

ClientFactory = Callable[[], Any]  # -> an httpx2.AsyncClient (or httpx.AsyncClient) usable with `async with`


def studio_path(home: str | os.PathLike | None = None) -> Path:
    return credit_mcp_home(home) / STUDIO_FILE


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def write_studio_info(home: str | os.PathLike | None, url: str, pid: int | None = None) -> Path:
    path = studio_path(home)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = {"url": url, "pid": pid if pid is not None else os.getpid(), "started": iso(utcnow())}
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(info, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def read_studio_info(home: str | os.PathLike | None = None) -> dict[str, Any] | None:
    """The live studio's ``studio.json``, or None when there is none (missing, unreadable, or its pid is gone)."""
    try:
        info = json.loads(studio_path(home).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or not isinstance(info.get("url"), str):
        return None
    try:
        pid = int(info.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    return info if _pid_alive(pid) else None


def other_studio(home: str | os.PathLike | None = None) -> dict[str, Any] | None:
    """The live studio's ``studio.json`` when it belongs to another process, else None."""
    info = read_studio_info(home)
    return info if info is not None and int(info["pid"]) != os.getpid() else None


def remove_studio_info(home: str | os.PathLike | None = None, pid: int | None = None) -> None:
    """Remove ``studio.json`` if it is ours (another studio may have replaced it)."""
    path = studio_path(home)
    pid = pid if pid is not None else os.getpid()
    with contextlib.suppress(OSError, ValueError):
        info = json.loads(path.read_text())
        if int(info.get("pid") or 0) == pid:
            path.unlink()


def _default_client(timeout_s: float) -> Any:
    import httpx2  # a dependency of the mcp SDK

    # trust_env=False: never route a localhost call (with the bearer token) through an HTTP proxy from the env.
    return httpx2.AsyncClient(trust_env=False, timeout=timeout_s)


class StudioNotRunning(Exception):
    """No live ``studio.json``, or no token in ``$CREDIT_MCP_HOME/token``: there is no studio to ask."""


class StudioEndpoint:
    """The running CREDIT Studio, as seen from another process: where it is (``studio.json``), the bearer token
    (``Settings.token_path``) and the HTTP client every call uses."""

    def __init__(self, home: str | os.PathLike | None = None, client_factory: Callable[[float], Any] | None = None):
        self.home = credit_mcp_home(home)
        self.client_factory = client_factory or _default_client

    def locate(self) -> tuple[str, str] | None:
        """``(base_url, token)`` of the live studio, or None."""
        info = read_studio_info(self.home)
        if info is None:
            return None
        try:
            token = Settings(home=self.home).token_path.read_text().strip()
        except OSError:
            return None
        return (info["url"].rstrip("/"), token) if token else None

    async def request(self, method: str, path: str, *, timeout_s: float, json: Any = None,
                      params: dict[str, Any] | None = None) -> Any:  # fmt: skip
        """One authenticated request; returns the response. Raises ``StudioNotRunning`` before any network attempt
        when there is no studio; transport errors (connect, timeout) propagate for the caller to map."""
        studio = self.locate()
        if studio is None:
            raise StudioNotRunning()
        url, token = studio
        async with self.client_factory(timeout_s) as client:
            return await client.request(method, url + path, json=json, params=params,
                                        headers={"Authorization": f"Bearer {token}"})  # fmt: skip


class StudioDelegateTransport(Transport):
    """One-shot verbs for an ``inproc`` host, run by the studio over its session."""

    kind = "inproc"

    def __init__(self, profile: HostProfile, home: str | os.PathLike | None = None,
                 client_factory: Callable[[float], Any] | None = None):  # fmt: skip
        super().__init__(profile)
        self.home = credit_mcp_home(home)
        self.endpoint = StudioEndpoint(self.home, client_factory)

    def login_hint(self) -> str:
        from .inproc import login_hint

        return login_hint(self.host, studio_running=False)

    def _no_studio(self, why: str = "CREDIT Studio is not running") -> TransportError:
        return TransportError("needs_login", f"{why}. {self.login_hint()}.")

    async def call(self, verb: str, request: dict[str, Any] | None, timeout_s: float = 60) -> dict[str, Any]:
        body = {"verb": verb, "request": request or {}, "timeout_s": timeout_s}
        try:
            resp = await self.endpoint.request("POST", f"/api/remote/{self.host}", json=body, timeout_s=timeout_s + 15)
        except StudioNotRunning:
            raise self._no_studio() from None
        except Exception as e:
            if "timeout" in type(e).__name__.lower():
                raise TransportError("timeout", f"{verb} on {self.host} (through CREDIT Studio) timed out") from None
            raise self._no_studio("CREDIT Studio did not answer") from None
        return self._map(resp, verb)

    def _map(self, resp: Any, verb: str) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            data = None
        if resp.status_code == 200 and isinstance(data, dict) and "ok" in data:
            return data
        if resp.status_code == 401:
            raise self._no_studio("CREDIT Studio refused the token in $CREDIT_MCP_HOME/token")
        err = (data or {}).get("error") if isinstance(data, dict) else None
        if not isinstance(err, dict):
            raise TransportError("crashed", f"CREDIT Studio answered {verb} with HTTP {resp.status_code}")
        code = str(err.get("code") or "internal")
        message = str(err.get("message") or f"{verb} failed in CREDIT Studio")
        if code == "needs_login":
            raise TransportError("needs_login", message)
        if code == "unreachable":
            kind = (err.get("data") or {}).get("kind")
            raise TransportError("timeout" if kind == "timeout" else "unreachable", message)
        # Anything else is shaped like a remote error, so RemoteClient raises ServiceError(code, …) as usual.
        return {"ok": False, "error": {"code": code, "message": message, "fix": err.get("fix"),
                                       "data": err.get("data") if isinstance(err.get("data"), dict) else None}}

    async def open_stream(self, verb: str) -> Stream:
        raise TransportError("needs_login", f"{verb} is not delegated to CREDIT Studio (only the owner follows).")

    async def status(self) -> ConnectionStatus:
        from .inproc import needs_login_status

        try:
            resp = await self.endpoint.request("GET", "/api/connection", params={"host": self.host}, timeout_s=15.0)
            rows = resp.json() if resp.status_code == 200 else None
        except StudioNotRunning:
            return needs_login_status(self.host, studio_running=False)
        except Exception:
            rows = None
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            return needs_login_status(self.host, "CREDIT Studio did not answer", studio_running=False)
        try:
            st = ConnectionStatus.model_validate(rows[0])
        except ValueError:
            return needs_login_status(self.host, "CREDIT Studio did not answer", studio_running=False)
        st.detail = f"{st.detail} (through CREDIT Studio)" if st.detail else "through CREDIT Studio"
        return st
