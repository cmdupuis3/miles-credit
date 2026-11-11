"""Entry points: `credit-mcp` (stdio MCP plus doctor / hosts / add-host / studio-link) and `credit-studio` (HTTP)."""

from __future__ import annotations

import argparse
import inspect
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Standard library only at import time: `serve` and `credit-studio` confine themselves before loading any
# dependency (DESIGN §10.3), so third-party modules are imported inside the functions, after ensure_sandboxed.
if TYPE_CHECKING:
    from credit_mcp.core.service import Service


LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _fail(msg: str, code: int = 2) -> None:
    print(f"credit-mcp: {msg}", file=sys.stderr)
    raise SystemExit(code)


def _home(arg: str | None) -> Path:
    from credit_mcp.core.settings import credit_mcp_home

    return credit_mcp_home(arg)


def make_service(home: Path | None = None) -> Service:
    """Build the real `Service` from `credit_mcp.core.service` (imported lazily)."""
    try:
        from credit_mcp.core.service import Service  # type: ignore[import-not-found]
    except ImportError as e:
        _fail(f"the core service is not available ({e}). Install credit-mcp completely, or check that "
              "credit_mcp/core/service.py exists.")
    params = inspect.signature(Service).parameters
    if home is not None and "home" in params:
        return Service(home=home)
    if home is not None:
        os.environ["CREDIT_MCP_HOME"] = str(home)
    return Service()


# ---------------------------------------------------------------------------
# credit-mcp
# ---------------------------------------------------------------------------


async def _serve_stdio(home: Path | None) -> None:
    from .mcp_server import build_server

    service = make_service(home)
    await service.start()
    try:
        await build_server(service).run_stdio_async()
    finally:
        await service.stop()


async def _doctor(home: Path | None, host: str | None) -> int:
    service = make_service(home)
    await service.start()
    try:
        statuses = await service.connection_status(host)
    finally:
        await service.stop()
    bad = 0
    for st in statuses:
        line = f"{st.host:<12} {st.state}"
        if st.master_age_s is not None:
            line += f"  (SSH master up {st.master_age_s / 60:.0f} min)"
        if st.detail:
            line += f"  {st.detail}"
        if st.remote:
            line += f"  credit {st.remote.get('credit_version', '?')} on {st.remote.get('system', '?')}"
        print(line)
        if st.state == "needs_login" and st.login_command:
            print(f"{'':12} log in with: {st.login_command}")
        if st.state not in ("connected", "local"):
            bad += 1
    for name, prof in _profiles(home).items():
        if prof.transport == "ssh" and (host is None or host == name):
            print(f"{'':12} tip: {name} uses OpenSSH with a ControlMaster socket, which any process running as you can "
                  f"use. Switch to the in-process session held by CREDIT Studio: credit-mcp add-host {name} --ssh "
                  f"USER@HOSTNAME --python {prof.python}, then run credit-studio and click Connect.")
    if not statuses:
        print("No hosts configured. Add one with: credit-mcp add-host NAME --ssh ALIAS --python PATH")
        return 1
    return 1 if bad else 0


def _profiles(home: Path | None) -> dict[str, Any]:
    try:
        from credit_mcp.core.settings import load_settings

        return load_settings(home).hosts
    except Exception:
        return {}


def _hosts(home: Path | None) -> int:
    from credit_mcp.core.settings import load_settings

    s = load_settings(home)
    if not s.hosts:
        print(f"No hosts in {s.config_path}. Add one with: credit-mcp add-host NAME --ssh ALIAS --python PATH")
        return 1
    default = s.resolve_default()
    for name, h in s.hosts.items():
        where = f"{h.transport} {h.ssh}" if h.transport in ("ssh", "inproc") else "local"
        print(f"{'*' if name == default else ' '} {name:<12} {where:<24} {h.python}")
    return 0


def _add_host(home: Path | None, args: argparse.Namespace) -> int:
    from credit_mcp.core.settings import HostProfile, load_settings

    if not args.local and not args.ssh:
        _fail("add-host needs --ssh ALIAS (or --local for this machine)")
    env: dict[str, str] = {}
    for item in args.env or []:
        if "=" not in item:
            _fail(f"--env expects K=V, got {item!r}")
        k, v = item.split("=", 1)
        env[k] = v
    if args.local and args.openssh:
        _fail("--openssh applies to --ssh hosts only")
    transport = "local" if args.local else ("ssh" if args.openssh else "inproc")
    s = load_settings(home)
    profile: dict[str, Any] = {"transport": transport, "python": args.python, "env": env}
    if not args.local:
        profile["ssh"] = args.ssh
    s.hosts[args.name] = HostProfile.from_dict(args.name, profile)
    if transport == "ssh":
        print(f"warning: --openssh uses an OpenSSH ControlMaster socket. While it is open, any process running as you "
              f"(including an AI assistant's shell) can run commands on {args.name} without 2FA. The default, an "
              "in-process session held by CREDIT Studio, avoids this.", file=sys.stderr)
    elif transport == "inproc" and "@" not in args.ssh:
        print(f"note: the in-process session does not read ~/.ssh/config. If {args.ssh!r} is an alias there, use "
              "--ssh USER@HOSTNAME instead.", file=sys.stderr)
    if args.default or not s.default_host or s.default_host not in s.hosts:
        s.default_host = args.name
    s.save()
    print(f"Saved host {args.name!r} to {s.config_path}" + (" (default)" if s.default_host == args.name else ""))
    if transport == "inproc":
        print(f"Connect with: credit-studio, open the URL it prints, and click Connect next to {args.name}.")
    print("Check it with: credit-mcp doctor")
    return 0


def _studio_link(home: Path | None) -> int:
    """No longer mints links: a link makes a browser session, which can approve, so the token on disk mustn't get one
    (S4). Explain where links come from instead."""
    print("A new one-time login link comes from CREDIT Studio itself: press Enter in the terminal where credit-studio "
          "runs, or click 'Make a one-time login link' on the studio page in a browser that is already logged in.",
          file=sys.stderr)  # fmt: skip
    return 1


def main_mcp(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="credit-mcp", description="CREDIT MCP server (stdio) and host setup.")
    p.add_argument("--home", help="settings dir (default $CREDIT_MCP_HOME or ~/.credit-mcp)")
    sub = p.add_subparsers(dest="cmd")
    sv = sub.add_parser("serve", help="run the MCP server on stdio (the default)")
    sv.add_argument("--no-sandbox", action="store_true",
                    help="run without the OS sandbox (not recommended; see DESIGN.md §10.3)")
    d = sub.add_parser("doctor", help="show the connection status of each host")
    d.add_argument("--host")
    sub.add_parser("hosts", help="list configured hosts")
    sub.add_parser("studio-link", help="explain how to get another login link (from the studio itself)")
    a = sub.add_parser("add-host", help="add or replace a host in config.yaml")
    a.add_argument("name")
    a.add_argument("--ssh", help="user@host (an ssh alias only with --openssh)")
    a.add_argument("--python", required=True, help="absolute path of a Python that can import credit")
    a.add_argument("--local", action="store_true", help="the host is this machine (no ssh)")
    a.add_argument("--openssh", action="store_true",
                   help="use OpenSSH and a ControlMaster socket instead of the studio's in-process session "
                        "(any same-user process can use the socket)")
    a.add_argument("--env", action="append", metavar="K=V", help="extra environment for remote verbs")
    a.add_argument("--default", action="store_true", help="make it the default host")
    args = p.parse_args(argv)
    home = _home(args.home) if args.home else None

    if args.cmd in (None, "serve"):
        from credit_mcp.core.sandbox import ensure_sandboxed
        from credit_mcp.core.settings import load_settings

        ensure_sandboxed(load_settings(home), "serve", "main_mcp", sys.argv[1:] if argv is None else argv,
                         no_sandbox=getattr(args, "no_sandbox", False))  # fmt: skip
        # stdout belongs to the MCP protocol; logs go to stderr.
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
        import anyio

        anyio.run(_serve_stdio, home)
        return
    if args.cmd == "doctor":
        import anyio

        raise SystemExit(anyio.run(_doctor, home, args.host))
    if args.cmd == "hosts":
        raise SystemExit(_hosts(home))
    if args.cmd == "add-host":
        raise SystemExit(_add_host(home, args))
    if args.cmd == "studio-link":
        raise SystemExit(_studio_link(home))


# ---------------------------------------------------------------------------
# credit-studio
# ---------------------------------------------------------------------------


def _offer_links(app: Any, shown: str, port: int) -> None:
    """Enter in the studio's own terminal prints a new one-time login link. The terminal is the person's; no API
    hands out links to the token."""
    if not sys.stdin.isatty():
        return
    import threading

    def loop() -> None:
        for _ in sys.stdin:
            print(f"CREDIT Studio: http://{shown}:{port}/login?t={app.state.login_codes.issue()}", flush=True)

    threading.Thread(target=loop, name="login-links", daemon=True).start()


def main_studio(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="credit-studio", description="CREDIT Studio: local web API, SSE and MCP over HTTP.")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1; keep it local)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--home", help="settings dir (default $CREDIT_MCP_HOME or ~/.credit-mcp)")
    p.add_argument("--allow-remote", action="store_true",
                   help="allow binding a non-loopback address (exposes the studio to the network)")
    p.add_argument("--no-sandbox", action="store_true",
                   help="run without the OS sandbox (not recommended; see DESIGN.md §10.3)")
    p.add_argument("--ssh-debug", action="store_true",
                   help="log the SSH handshake and login steps to stderr (asyncssh debug level 2: no packet "
                        "contents, so no credentials)")
    args = p.parse_args(argv)
    if args.host not in LOOPBACK and not args.allow_remote:
        _fail(f"refusing to bind {args.host}: credit-studio serves only this machine. Use --host 127.0.0.1, or "
              "pass --allow-remote if you really mean to expose it (the token still applies).")
    from credit_mcp.core.sandbox import ensure_sandboxed, studio_ports
    from credit_mcp.core.settings import load_settings

    settings = load_settings(_home(args.home) if args.home else None)
    ensure_sandboxed(settings, "studio", "main_studio", sys.argv[1:] if argv is None else argv, port=args.port,
                     listen_any=args.host not in LOOPBACK, no_sandbox=args.no_sandbox)  # fmt: skip
    if args.port not in studio_ports(settings):
        print(f"warning: credit-mcp serve looks for the studio on port(s) "
              f"{', '.join(map(str, sorted(studio_ports(settings))))}. Add `studio_port: {args.port}` under "
              "`options:` in config.yaml so it can reach this one.", file=sys.stderr)  # fmt: skip
    from credit_mcp.core.delegate import other_studio
    from credit_mcp.core.settings import ensure_token

    from .http_app import create_app, studio_server

    running = other_studio(_home(args.home) if args.home else None)
    if running is not None:
        _fail(f"CREDIT Studio is already running (pid {running['pid']}): open {running['url']}, or stop it first.",
              code=3)  # fmt: skip

    if args.ssh_debug:
        import asyncssh

        asyncssh.set_debug_level(2)  # never 3: level 3 dumps packets, which would include passwords
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
        for name in ("asyncssh", "credit_mcp.core.inproc"):
            logging.getLogger(name).addHandler(handler)
            logging.getLogger(name).setLevel(logging.DEBUG)
            logging.getLogger(name).propagate = False  # one copy of each line
    home = _home(args.home) if args.home else None
    token = ensure_token(home)
    service = make_service(home)
    app = create_app(service, token, port=args.port, bind_host=args.host)
    if args.host not in LOOPBACK:
        print(f"warning: binding {args.host} (--allow-remote); anyone who can reach it and has the token can "
              "drive your HPC runs.", file=sys.stderr)
    shown = "127.0.0.1" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host
    code = app.state.login_codes.issue()
    print(f"CREDIT Studio: http://{shown}:{args.port}/login?t={code}", flush=True)
    print("  (one-time link, valid 10 minutes; press Enter here for another)", flush=True)
    _offer_links(app, shown, args.port)
    print(f"MCP over HTTP: http://{shown}:{args.port}/mcp  (Authorization: Bearer <contents of "
          f"{_home(args.home) / 'token'}>)", flush=True)
    server = studio_server(app, host=args.host, port=args.port)
    server.run()
    if not server.started:  # e.g. the port is taken: uvicorn has logged why; exit like uvicorn.run does
        sys.exit(3)


if __name__ == "__main__":  # pragma: no cover
    main_mcp()
