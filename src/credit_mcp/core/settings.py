"""``$CREDIT_MCP_HOME`` and ``config.yaml`` (CONTRACTS "Settings")."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

TRANSPORTS = ("inproc", "ssh", "local")
DEFAULT_PORT = 22

DEFAULT_OPTIONS: dict[str, Any] = {
    "sync_queued_every_s": 300,
    "follow_interval_s": 2,
    "plan_ttl_s": 1800,
}


def parse_target(ssh: str) -> tuple[str | None, str, int]:
    """``user@host[:port]`` (or ``host``) → (user, host, port). ``[v6addr]:port`` is accepted too."""
    user, _, hostport = ssh.rpartition("@")
    host, port = hostport, DEFAULT_PORT
    if hostport.startswith("["):
        end = hostport.find("]")
        host = hostport[1:end]
        rest = hostport[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
    elif hostport.count(":") == 1:
        h, _, p = hostport.partition(":")
        if p.isdigit():
            host, port = h, int(p)
    return (user or None), host, port


def credit_mcp_home(home: str | os.PathLike | None = None) -> Path:
    """The settings directory: the argument, else ``$CREDIT_MCP_HOME``, else ``~/.credit-mcp``."""
    if home is not None:
        return Path(home).expanduser()
    env = os.environ.get("CREDIT_MCP_HOME")
    if env:
        return Path(env).expanduser()
    return Path("~/.credit-mcp").expanduser()


@dataclass
class HostProfile:
    name: str
    transport: str = "ssh"  # inproc | ssh | local (CONTRACTS "Transports")
    ssh: str | None = None
    python: str = "python"
    env: dict[str, str] = field(default_factory=dict)
    control_persist: str = "8h"
    connect_timeout_s: float = 20

    @classmethod
    def from_dict(cls, name: str, d: dict[str, Any]) -> "HostProfile":
        d = dict(d or {})
        # A profile written before inproc existed has no `transport` (or says ssh): it keeps the OpenSSH mechanism.
        transport = str(d.get("transport") or ("ssh" if d.get("ssh") else "local"))
        if transport not in TRANSPORTS:
            raise ValueError(f"host {name!r}: transport must be one of {', '.join(TRANSPORTS)}, got {transport!r}")
        if transport == "ssh" and not d.get("ssh"):
            raise ValueError(f"host {name!r}: transport ssh needs an `ssh:` alias or user@host")
        if transport == "inproc" and not d.get("ssh"):
            raise ValueError(f"host {name!r}: transport inproc needs `ssh: user@host`")
        env = {str(k): str(v) for k, v in (d.get("env") or {}).items()}
        return cls(
            name=name,
            transport=transport,
            ssh=d.get("ssh"),
            python=str(d.get("python") or "python"),
            env=env,
            control_persist=str(d.get("control_persist") or "8h"),
            connect_timeout_s=float(d.get("connect_timeout_s") or 20),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"transport": self.transport, "python": self.python}
        if self.ssh:
            out["ssh"] = self.ssh
        if self.env:
            out["env"] = dict(self.env)
        if self.transport == "ssh":
            out["control_persist"] = self.control_persist
        if self.transport in ("ssh", "inproc"):
            out["connect_timeout_s"] = self.connect_timeout_s
        return out


@dataclass
class Settings:
    home: Path
    hosts: dict[str, HostProfile] = field(default_factory=dict)
    default_host: str | None = None
    options: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_OPTIONS))

    @property
    def cache_path(self) -> Path:
        return self.home / "cache.sqlite"

    @property
    def config_path(self) -> Path:
        return self.home / "config.yaml"

    @property
    def token_path(self) -> Path:
        return self.home / "token"

    def option(self, key: str) -> Any:
        return self.options.get(key, DEFAULT_OPTIONS.get(key))

    def resolve_default(self) -> str | None:
        if self.default_host and self.default_host in self.hosts:
            return self.default_host
        return next(iter(self.hosts), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "default_host": self.default_host,
            "hosts": {n: h.to_dict() for n, h in self.hosts.items()},
            "options": dict(self.options),
        }

    def save(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".yaml.tmp")
        tmp.write_text(yaml.safe_dump(self.to_dict(), sort_keys=False))
        os.replace(tmp, self.config_path)


def load_settings(home: str | os.PathLike | None = None) -> Settings:
    """Load ``config.yaml`` from the settings directory. A missing file gives empty settings."""
    root = credit_mcp_home(home)
    s = Settings(home=root)
    path = root / "config.yaml"
    if not path.exists():
        return s
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping")
    for name, hd in (data.get("hosts") or {}).items():
        s.hosts[str(name)] = HostProfile.from_dict(str(name), hd or {})
    s.default_host = data.get("default_host")
    opts = dict(DEFAULT_OPTIONS)
    opts.update(data.get("options") or {})
    s.options = opts
    return s


def ensure_token(home: str | os.PathLike | None = None) -> str:
    """Return the bearer token for the HTTP faces, creating it if missing.

    Every call (re)applies the permissions: the settings dir 0700 and the token file 0600.
    """
    root = credit_mcp_home(home)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    path = root / "token"
    tok = ""
    if path.exists():
        os.chmod(path, 0o600)
        tok = path.read_text().strip()
    if not tok:
        tok = secrets.token_urlsafe(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(tok + "\n")
    os.chmod(path, 0o600)
    return tok
