"""Self-sandboxing for ``credit-mcp serve`` and ``credit-studio`` (DESIGN §10.3, CONTRACTS "Self-sandboxing").

At start-up, before importing any dependency but yaml, each of them re-executes itself under an OS sandbox built
from its settings, then checks that it is confined before doing anything else:
- **macOS:** a Seatbelt profile via ``/usr/bin/sandbox-exec``. Files under ``$HOME`` are denied except
  ``$CREDIT_MCP_HOME`` and the Python install; writes go only there; network is the studio's loopback port and,
  for the studio, the HPC hosts' SSH ports; only our own Python (and ``ssh``, in OpenSSH mode) can be executed;
  mach services are an allow-list.
- **Linux:** bubblewrap (``bwrap``). It confines the filesystem the same way and gets its own pid, IPC and UTS
  namespaces; it cannot filter connections.

The policy comes from ``config.yaml`` (and ``~/.credit/remote.yaml`` for a ``local`` host). The sandbox can't write
either, so code running inside it can't widen its next start. It fails closed: when no sandbox can be started, the
process exits unless ``--no-sandbox`` was passed (which prints a warning). What a host type adds:
- ``inproc``: the studio connects to the host's SSH port; ``serve`` only talks to the studio.
- ``ssh`` (OpenSSH opt-in): ``ssh`` reads ``~/.ssh`` and its agent, keeps sockets in ``/tmp/credit-mcp-<uid>``, runs
  ``/bin/sh`` for ProxyJump and may connect anywhere, so this mode confines files only.
- ``local``: ``credit.remote`` and the scheduler commands run as children and inherit the sandbox. They may read
  everything except credential stores and write only ``~/.credit``, ``~/.cache``, the ``remote.yaml`` roots and
  ``CREDIT_REMOTE_ALLOW``; exec and network stay open (``qsub`` talks to the PBS server).

Known limits: SSH port 22 is open to any address (Seatbelt can't match host names); reads outside ``$HOME`` are not
filtered; on Linux, connections (incl. abstract Unix sockets) are not filtered.
"""

from __future__ import annotations

# Only the standard library, yaml and settings: this runs before confinement (DESIGN §10.3).
import ctypes
import os
import pwd
import shutil
import stat
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

from .settings import DEFAULT_PORT, Settings, parse_target

MARKER = "CREDIT_MCP_SANDBOX"  # set on the re-exec; its value is the mechanism ("seatbelt" | "bwrap")
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
DEFAULT_STUDIO_PORT = 8765
Role = Literal["serve", "studio"]
MECHANISM = {"darwin": "seatbelt", "linux": "bwrap"}

# Credential stores a `local` host's children may never read (they may read the rest of $HOME).
SECRET_DIRS = (
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".netrc", ".config/gcloud", ".config/gh",
    ".password-store", ".credit-mcp", "Library/Keychains", "Library/Cookies",
    "Library/Application Support/Google/Chrome", "Library/Application Support/Firefox", "Library/Safari",
    ".mozilla", ".config/google-chrome", ".config/chromium",
)  # fmt: skip
# Mach services a confined Python needs (user and DNS lookups, notifications, logging); everything else is denied:
# the keychain, preferences (cfprefsd), Spotlight, FSEvents, the clipboard, AppleEvents, LaunchServices.
ALLOWED_MACH = (
    "com.apple.system.opendirectoryd.libinfo", "com.apple.system.opendirectoryd.membership",
    "com.apple.system.notification_center", "com.apple.system.logger", "com.apple.logd",
    "com.apple.diagnosticd", "com.apple.SystemConfiguration.configd",
    "com.apple.SystemConfiguration.DNSConfiguration", "com.apple.dnssd.service",
)  # fmt: skip
# Passed through to the sandboxed process; everything else (API tokens, DBUS/X11/agent sockets) is dropped.
KEEP_ENV = ("USER", "LOGNAME", "PATH", "SHELL", "LANG", "TZ", "TERM", "NO_COLOR", "PYTHONPATH", "VIRTUAL_ENV")
KEEP_ENV_PREFIXES = ("LC_", "CREDIT_")


class SandboxUnavailable(RuntimeError):
    """No sandbox could be started (and ``--no-sandbox`` was not passed)."""


@dataclass
class Spec:
    """What one process may touch. Paths are absolute; ``None`` for ``exec_paths`` means unrestricted."""

    user_home: Path
    read: list[Path] = field(default_factory=list)  # under user_home: readable
    write: list[Path] = field(default_factory=list)  # anywhere: readable and writable
    no_write: list[Path] = field(default_factory=list)  # inside `write`, still never writable (the policy files)
    deny_read: list[Path] = field(default_factory=list)  # only when home_readable: still never readable
    home_readable: bool = False  # `local` hosts: the rest of $HOME is readable (minus deny_read)
    exec_paths: list[Path] | None = field(default_factory=list)
    loopback_ports: set[int] = field(default_factory=set)  # connect to 127.0.0.1/::1
    tcp_ports: set[int] = field(default_factory=set)  # connect to any address
    any_network: bool = False
    unix_sockets: list[Path] = field(default_factory=list)  # connect to these sockets (or sockets under dirs)
    listen_port: int | None = None
    listen_any: bool = False  # `credit-studio --allow-remote`: listen on every address, not just loopback
    env: dict[str, str] = field(default_factory=dict)
    keep_env: tuple[str, ...] = ()  # extra variables to pass through (SSH_AUTH_SOCK in OpenSSH mode)
    role: Role = "serve"


# ---------------------------------------------------------------------------
# What a process needs
# ---------------------------------------------------------------------------


def real_home() -> Path:
    """The account's home from the password database: ``$HOME`` can be changed by whoever starts us."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _real(paths: Iterable[str | os.PathLike]) -> list[Path]:
    """Each path and its resolved form (Seatbelt matches resolved paths; /tmp is /private/tmp on macOS)."""
    out: list[Path] = []
    for p in paths:
        p = Path(p).expanduser()
        for q in (p.absolute(), p.resolve()):
            if q not in out:
                out.append(q)
    return out


def python_paths() -> list[Path]:
    """The interpreter, its install and everything on ``sys.path`` (venv, stdlib, an editable checkout)."""
    import credit_mcp

    paths = [sys.prefix, sys.base_prefix, sys.exec_prefix, Path(sys.executable).parent,
             Path(credit_mcp.__file__).resolve().parents[1]]  # fmt: skip
    paths += [p for p in sys.path if p and Path(p).exists()]
    return _real(paths)


def _remote_roots(user_home: Path, env: dict[str, str]) -> list[Path]:
    """Folders a `local` host's credit.remote may write: its ``remote.yaml`` roots and ``CREDIT_REMOTE_ALLOW``."""
    roots: list[str] = []
    try:
        doc = yaml.safe_load((user_home / ".credit" / "remote.yaml").read_text()) or {}
        roots += [str(r) for r in doc.get("roots") or []]
    except (OSError, yaml.YAMLError, AttributeError):
        pass
    for value in (env.get("CREDIT_REMOTE_ALLOW"), os.environ.get("CREDIT_REMOTE_ALLOW")):
        roots += [r for r in (value or "").split(os.pathsep) if r]
    return _real(os.path.expandvars(r) for r in roots)


def studio_ports(settings: Settings) -> set[int]:
    """Where `serve` may find the studio: the default port and ``options.studio_port``. Never ``studio.json``,
    which the sandbox itself can write."""
    ports = {DEFAULT_STUDIO_PORT}
    if settings.option("studio_port"):
        ports.add(int(settings.option("studio_port")))
    return ports


def build_spec(settings: Settings, role: Role, port: int | None = None, user_home: Path | None = None,
               listen_any: bool = False) -> Spec:  # fmt: skip
    """The sandbox for ``serve`` (stdio MCP) or ``studio`` (HTTP on ``port``), from the configured hosts."""
    home = (user_home or real_home()).absolute()
    mcp_home = settings.home.absolute()
    spec = Spec(
        user_home=home,
        read=python_paths(),
        write=_real([mcp_home]),
        no_write=_real([settings.config_path, settings.config_path.with_name("config.yaml.tmp")]),
        exec_paths=_real([sys.executable]),
        loopback_ports=studio_ports(settings) | ({port} if port else set()),
        listen_port=port if role == "studio" else None,
        listen_any=listen_any,
        # A private temp dir (sqlite, tempfile), and no .pyc writes into the install.
        env={"HOME": str(home), "TMPDIR": str(mcp_home / "tmp"), "PYTHONDONTWRITEBYTECODE": "1"},
        role=role,
    )
    if role == "serve":
        spec.no_write += _real([mcp_home / "known_hosts"])  # only the studio trusts host keys
    for h in settings.hosts.values():
        if h.transport == "inproc" and role == "studio":
            spec.tcp_ports.add(parse_target(h.ssh or "")[2] or DEFAULT_PORT)
        elif h.transport == "ssh":
            control = Path(f"/tmp/credit-mcp-{os.getuid()}")
            spec.read += _real([home / ".ssh"])
            spec.write += _real([control, home / ".ssh" / "known_hosts"])  # not ~/.ssh: config runs commands
            spec.exec_paths = None  # ssh, ps, and /bin/sh for ProxyJump / Match exec
            spec.unix_sockets += _real([control])
            if os.environ.get("SSH_AUTH_SOCK"):
                spec.unix_sockets += _real([os.environ["SSH_AUTH_SOCK"]])
                spec.keep_env += ("SSH_AUTH_SOCK",)
            spec.any_network = True  # ProxyJump, any port: OpenSSH mode confines files only
        elif h.transport == "local":
            spec.home_readable = True
            spec.deny_read += [q for d in SECRET_DIRS for q in _real([home / d]) if q not in _real([mcp_home])]
            spec.write += _real([home / ".credit", home / ".cache"]) + _remote_roots(home, h.env)
            spec.no_write += _real([home / ".credit" / "remote.yaml"])
            spec.exec_paths = None  # credit.remote runs qsub/qstat/sbatch/ps
            spec.any_network = True  # the scheduler client talks to its server
    spec.write = list(dict.fromkeys(spec.write))
    for p in spec.write:  # a write root at or above $HOME would make all of it writable (and persistent)
        if p == Path("/") or p == home or p in home.parents or p in home.resolve().parents or p == home.resolve():
            raise SandboxUnavailable(f"refusing a sandbox that can write {p} (it contains your home folder); check "
                                     "CREDIT_MCP_HOME, ~/.credit/remote.yaml roots and CREDIT_REMOTE_ALLOW")
    return spec


def sandbox_env(spec: Spec, mechanism: str) -> dict[str, str]:
    """The environment of the sandboxed process: an allow-list, plus ours."""
    keep = {k: v for k, v in os.environ.items()
            if k in KEEP_ENV or k in spec.keep_env or k.startswith(KEEP_ENV_PREFIXES)}  # fmt: skip
    return {**keep, **spec.env, MARKER: mechanism}


# ---------------------------------------------------------------------------
# macOS: Seatbelt
# ---------------------------------------------------------------------------


def _q(path: Path | str) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ancestors(paths: Iterable[Path]) -> list[Path]:
    """Every parent directory of the allowed paths (``realpath`` and ``stat`` walk them)."""
    out: set[Path] = set()
    for p in paths:
        out.update(p.parents)
    return sorted(out)


def seatbelt_profile(spec: Spec) -> str:
    """An SBPL profile. Later rules win, so each deny is followed by its exceptions."""
    homes = _real([spec.user_home])
    lines = ["(version 1)", "(allow default)"]
    # Files. Reads under $HOME are denied except our paths; writes are denied everywhere except our paths.
    lines += [f"(deny file-read* file-write* (subpath {_q(h)}))" for h in homes]
    lines += ["(deny file-write*)", '(deny file-read* (subpath "/Volumes"))']  # other disks
    if spec.home_readable:
        lines += [f"(allow file-read* (subpath {_q(h)}))" for h in homes]
        lines += [f"(deny file-read* (subpath {_q(p)}))" for p in spec.deny_read]
    readable = spec.read + spec.write
    lines.append("(allow file-read-metadata " + " ".join(f"(literal {_q(p)})" for p in _ancestors(readable)) + ")")
    lines.append("(allow file-read* " + " ".join(f"(subpath {_q(p)})" for p in readable) + ")")
    lines.append("(allow file-write* " + " ".join(f"(subpath {_q(p)})" for p in spec.write)
                 + ' (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper"))')  # fmt: skip
    if spec.no_write:
        lines.append("(deny file-write* " + " ".join(f"(literal {_q(p)})" for p in spec.no_write) + ")")
    # Programs and other processes. With no children of our own, no signals to or inspection of other processes.
    if spec.exec_paths is not None:
        lines.append("(deny process-exec)")
        lines.append("(allow process-exec " + " ".join(f"(literal {_q(p)})" for p in spec.exec_paths) + ")")
        lines += ["(deny signal)", "(allow signal (target self))",
                  "(deny process-info*)", "(allow process-info* (target self))"]  # fmt: skip
    lines += ["(deny mach-lookup)",
              "(allow mach-lookup " + " ".join(f"(global-name {_q(n)})" for n in ALLOWED_MACH) + ")",
              "(deny appleevent-send)"]  # fmt: skip
    # Network.
    if not spec.any_network:
        lines.append("(deny network*)")
        allow = ['(remote unix-socket (path-literal "/private/var/run/mDNSResponder"))']  # DNS
        allow += [f'(remote ip "localhost:{p}")' for p in sorted(spec.loopback_ports)]
        allow += [f'(remote tcp "*:{p}")' for p in sorted(spec.tcp_ports)]
        lines.append("(allow network-outbound " + " ".join(allow) + ")")
        if spec.unix_sockets:
            lines.append("(allow network-outbound " + " ".join(f"(remote unix-socket (subpath {_q(p)}))"
                                                               for p in spec.unix_sockets) + ")")  # fmt: skip
        if spec.listen_port:
            local = f'(local ip "{"*" if spec.listen_any else "localhost"}:{spec.listen_port}")'
            lines.append(f"(allow network-bind {local}) (allow network-inbound {local})")
    return "\n".join(lines) + "\n"


def _macos_sandboxed() -> bool:
    """``sandbox_check(getpid(), NULL, SANDBOX_FILTER_NONE)``: 1 when this process is under any Seatbelt profile."""
    try:
        lib = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib")
        lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        lib.sandbox_check.restype = ctypes.c_int
        return lib.sandbox_check(os.getpid(), None, 0) == 1
    except (OSError, AttributeError):
        return False


# ---------------------------------------------------------------------------
# Linux: bubblewrap
# ---------------------------------------------------------------------------


def bwrap_argv(spec: Spec, bwrap: str = "bwrap") -> list[str]:
    """Read-only root, fresh ``$HOME``, ``/tmp`` and ``/run/user/<uid>``, then our paths bound back in. Own pid,
    IPC and UTS namespaces; the network is shared (the studio needs SSH, ``serve`` the studio's loopback port)."""
    argv = [bwrap, "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]  # fmt: skip
    if spec.role == "serve":
        argv.insert(2, "--new-session")  # no terminal to inject into (TIOCSTI); the studio keeps Ctrl-C
    run_user = Path(f"/run/user/{os.getuid()}")  # D-Bus session bus, gpg-agent, Wayland
    if run_user.is_dir():
        argv += ["--tmpfs", str(run_user)]
    for sock in ("/var/run/docker.sock", "/run/docker.sock"):
        if os.path.exists(sock):
            argv += ["--ro-bind", "/dev/null", sock]
    if spec.home_readable:
        argv += ["--ro-bind", str(spec.user_home), str(spec.user_home)]
        for p in spec.deny_read:
            if p.is_dir():
                argv += ["--tmpfs", str(p)]
            elif p.exists():
                argv += ["--ro-bind", "/dev/null", str(p)]
    else:
        argv += ["--tmpfs", str(spec.user_home)]
        argv += [a for p in spec.read if p.exists() and p.is_relative_to(spec.user_home)
                 for a in ("--ro-bind", str(p), str(p))]  # fmt: skip
    for p in spec.write + [s for s in spec.unix_sockets if s not in spec.write]:
        if p.exists():  # bwrap can only bind what exists; a missing run root just stays unwritable
            argv += ["--bind", str(p), str(p)]
    for p in spec.no_write:
        if p.exists():
            argv += ["--ro-bind", str(p), str(p)]
    return argv + ["--"]


def _linux_confined() -> bool:
    """bwrap mounts ``/`` read-only; an unconfined process sees its usual read-write root."""
    try:
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields = line.split()
            if len(fields) > 5 and fields[4] == "/":
                return "ro" in fields[5].split(",")
    except OSError:
        pass
    return False


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------


def _warn(msg: str) -> None:
    print(f"credit-mcp: {msg}", file=sys.stderr, flush=True)


def _check_confined(mech: str) -> None:
    """After the re-exec: the marker must match this platform's mechanism, and the sandbox must be ours."""
    if MECHANISM.get(sys.platform) != mech:
        _fail(f"{MARKER}={mech} does not match this platform; refusing to run unconfined.")
    if mech == "seatbelt":
        # Any profile passes sandbox_check; ours also refuses writes under $HOME.
        probe = real_home() / f".credit-mcp-sandbox-probe-{os.getpid()}"
        try:
            fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except PermissionError:
            if _macos_sandboxed():
                return
        except OSError:
            pass
        else:
            os.close(fd)
            probe.unlink(missing_ok=True)
        _fail("the sandbox is not the one credit-mcp builds; refusing to run.")
    if not _linux_confined():
        _fail(f"{MARKER}=bwrap is set but the root is writable here; refusing to run unconfined.")


def _check_control_dir(spec: Spec) -> None:
    """OpenSSH mode: ``/tmp/credit-mcp-<uid>`` must be ours and private, or another user could plant sockets."""
    control = Path(f"/tmp/credit-mcp-{os.getuid()}")
    if control not in spec.write:
        return
    if not control.exists():
        control.mkdir(mode=0o700)
    st = control.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        _fail(f"{control} is not a private directory owned by you; remove it and start again.")


def ensure_sandboxed(settings: Settings, role: Role, entry: str, args: Sequence[str], *, port: int | None = None,
                     listen_any: bool = False, no_sandbox: bool = False) -> None:  # fmt: skip
    """Return when this process may run: already confined by us, or ``--no-sandbox``. Otherwise re-exec under
    the sandbox (does not return), or exit when none can be started.

    The re-exec runs ``credit_mcp.faces.cli.<entry>`` with ``args`` (``sys.argv[1:]``), however the process was
    started (console script, ``python -m`` or ``-c``). ``-P`` keeps the working directory off ``sys.path``."""
    if no_sandbox:
        _warn("WARNING: running without a sandbox (--no-sandbox). A bug or a malicious dependency in credit-mcp "
              "could read or write anything you can.")
        return
    mech = os.environ.get(MARKER)
    if mech:
        _check_confined(mech)
        return
    try:
        spec = build_spec(settings, role, port, listen_any=listen_any)
    except SandboxUnavailable as e:
        _fail(str(e))
    tmp = Path(spec.env["TMPDIR"])
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(tmp, 0o700)
    _check_control_dir(spec)
    cmd = [sys.executable, "-P", "-c", f"from credit_mcp.faces.cli import {entry}; {entry}()", *args]
    if sys.platform == "darwin":
        if _macos_sandboxed():
            _fail("already inside another sandbox, and macOS does not allow a second one. Pass --no-sandbox to "
                  "rely on the outer sandbox.")
        if not os.access(SANDBOX_EXEC, os.X_OK):
            _fail(f"{SANDBOX_EXEC} is missing, so no sandbox can be started. Pass --no-sandbox to run anyway.")
        os.execve(SANDBOX_EXEC, [SANDBOX_EXEC, "-p", seatbelt_profile(spec), *cmd], sandbox_env(spec, "seatbelt"))
    if sys.platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        if not bwrap:
            _fail("bubblewrap (bwrap) is not installed, so no sandbox can be started. Install it, or pass "
                  "--no-sandbox to run anyway.")
        os.execve(bwrap, [*bwrap_argv(spec, bwrap), *cmd], sandbox_env(spec, "bwrap"))
    _fail(f"no sandbox is available on {sys.platform}. Pass --no-sandbox to run anyway.")


def _fail(msg: str) -> None:
    _warn(msg)
    raise SystemExit(2)
