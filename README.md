# credit-mcp

An MCP server for [CREDIT](https://github.com/NCAR/miles-credit), and the local service a CREDIT web app runs on.

It gives Claude (Code or Desktop), or any MCP client, typed tools for the whole CREDIT lifecycle:
- configure
- check
- plan
- submit
- watch training converge
- diagnose
- resume
- evaluate

It replaces `credit ask`. Instead of CREDIT embedding an LLM, the LLM host embeds CREDIT.

- **Runs on your laptop.** It reaches HPC only through short SSH commands, when it needs to. Jobs queue and run on
  their own; close the laptop and they keep going. The next time you open the app, one sync catches up.
- **Live training curves.** While the app is open, one streaming SSH channel per cluster delivers training loss,
  error metrics, learning rate and gradient norm every few seconds.
- **Spending allocation always takes two steps.** `plan_run` shows the exact batch scripts, and `start_run` only
  accepts a plan. When the client supports it, the user confirms the GPU-hours first.

Design: [DESIGN.md](DESIGN.md). Laptop-side interfaces: [CONTRACTS.md](CONTRACTS.md). The HPC side lives in
miles-credit (`credit.remote`, `credit.runs`, `credit.events`, `credit status`), and its protocol is specified in
[`docs/source/remote-protocol.md`](../miles-credit/docs/source/remote-protocol.md) there.

## Install

On the laptop (Python ≥ 3.11):

```bash
pip install -e /path/to/cmd/credit-mcp
```

On the HPC side, install miles-credit from a branch that includes `credit.remote`, in the conda env you already use
for CREDIT. Note the absolute path of that env's `python`.

## Connect a cluster

**1. Register the host** with your HPC username and the cluster's full hostname:

```bash
credit-mcp add-host casper --ssh $USER@casper.hpc.ucar.edu --python /glade/u/home/$USER/.conda/envs/credit/bin/python --default
```

**2. Run the studio, open the URL it prints, and click Connect:**

```bash
credit-studio
```

The Connect dialog asks for your password and the Duo prompt, exactly like a terminal login. The first time, it
shows the cluster's host key fingerprint; compare it with the one your HPC center publishes before you trust it.

**3. Check:**

```bash
credit-mcp doctor
```

- **The session lives in the studio, in memory.** There is no ControlMaster socket and nothing on disk except the
  trusted host keys (`$CREDIT_MCP_HOME/known_hosts`). It ends when you click Disconnect or quit the studio.
- **Claude uses the studio's session.** The `credit-mcp` process Claude starts never opens SSH itself: it sends its
  requests to the running studio. With no studio connected, tools still answer from the cache, marked stale, and
  actions report `needs_login` with a hint to open the studio and connect.
- **One host covers both machines.** From Casper, CREDIT submits to Derecho with `queue@server`
  (e.g. `main@desched1`), so you don't need a second login.
- **Credentials.** They go straight from the dialog to the SSH server. credit-mcp never logs or stores them.
- **`~/.ssh` is not used.** The in-process session reads no SSH config, keys or agent, so `--ssh` must be
  `user@hostname`, not an alias.

### Opt-in: your own OpenSSH and ControlMaster

If you prefer OpenSSH (for example, to reuse a ProxyJump from `~/.ssh/config`), register the host with `--openssh`.
While its ControlMaster socket is open, **any process running as you can run commands on the cluster without 2FA**,
including an AI assistant's shell; see Security setup below.

```
Host casper
  HostName casper.hpc.ucar.edu
  ControlMaster auto
  ControlPath ~/.ssh/cm-%r@%h:%p
  ControlPersist 8h
  ServerAliveInterval 15
  ServerAliveCountMax 3
```

```bash
credit-mcp add-host casper --openssh --ssh casper --python /glade/u/home/$USER/.conda/envs/credit/bin/python --default
ssh casper true      # log in once (2FA)
credit-mcp doctor
```

When the master expires, actions report `needs_login` with the exact command to run. Profiles created before the
in-process session existed keep using OpenSSH; `credit-mcp doctor` suggests switching them.

To work entirely on one machine (e.g. Claude Code running on a login node), register a local host:

```bash
credit-mcp add-host here --local --python "$(which python)" --default
```

## Use it from Claude

Claude Code:

```bash
claude mcp add credit -- credit-mcp serve
```

Claude Desktop (`claude_desktop_config.json`):

```json
{"mcpServers": {"credit": {"command": "credit-mcp", "args": ["serve"]}}}
```

Try:
- "Make me a WXFormer config for 1° ERA5 on Casper and check it"
- "Plan training on Derecho with 2 nodes"
- "How is my run converging?"
- "Why did job 2 stop?"

The server ships these workflow prompts:
- `new-experiment`
- `diagnose`
- `babysit`
- `evaluate`
- `migrate-gen1`
- `custom-component`

## CREDIT Studio (local HTTP service)

```bash
credit-studio --port 8765
```

It prints a one-time `http://127.0.0.1:8765/login?t=…` URL: it works once, for 10 minutes, and never contains
the token. Opening it sets an HttpOnly cookie for a browser session that lasts 7 days. For another link (a
second browser, or a lost cookie), press Enter in the studio's terminal, or use the button on the studio page.
Nothing that only has the token can get a link. `credit-studio --ssh-debug` logs the SSH handshake and login steps, without
credentials. It serves:

- `/api/*`: a JSON API (runs, plans, metrics, logs, configs)
- `/events`: Server-Sent Events, resumable with `Last-Event-ID`
- `/mcp`: MCP over streamable HTTP, with a `Bearer` token
- `/api/hosts/{host}/login`, `/logout`: the Connect dialog's in-process SSH login
- `/api/remote/{host}`: one `credit.remote` verb over the studio's session, for Claude's `credit-mcp`
- `/`: the host list with Connect and Disconnect, and a placeholder run list until the web app (`cmd/credit-gui`)
  lands

While it runs, the studio writes `$CREDIT_MCP_HOME/studio.json` (mode 0600) so other `credit-mcp` processes can find
it, and removes it on exit.

It binds only to 127.0.0.1. To reach a remote studio, use an SSH tunnel; don't use `--allow-remote`.

Claude and the studio can run at the same time. They share one cache (`~/.credit-mcp/cache.sqlite`). The studio
owns the live streams (a `credit-mcp` that started first hands them over), and the other reads events through the
cache.

## Security setup

What follows hardens today's build by hand. The plan to make credit-mcp and the studio safe by default, without
asking anyone to configure their LLM host, is DESIGN.md §10.

**credit-mcp and the studio sandbox themselves.** `credit-mcp serve` and `credit-studio` restart themselves
under an OS sandbox (Seatbelt on macOS, bubblewrap on Linux) built from your `config.yaml`:
- Under your home folder, they can read only their own Python install and `$CREDIT_MCP_HOME`, and write only
  `$CREDIT_MCP_HOME`.
- They can run no other program.
- They can connect only to the studio's local port and, for the studio, the clusters' SSH port.

A bug or a malicious dependency in credit-mcp then can't read your other files or keys, or send them anywhere.
`--openssh` and `--local` hosts widen it (see CONTRACTS.md, "Self-sandboxing"). The sandbox can't edit `config.yaml`, so nothing
running inside it can widen its next start. If you run the studio on a port other than 8765, add
`studio_port: <port>` under `options:` in `config.yaml` so `credit-mcp serve` is allowed to reach it.

If no sandbox can start, they refuse to run: for example, on Linux without `bwrap`, or when started inside another
sandbox, since macOS can't nest them. `--no-sandbox` runs them unconfined, with a warning:

```bash
claude mcp add credit -- credit-mcp serve --no-sandbox
```

**You approve what Claude spends or changes, in the studio.** For an in-process host, `start_run`, `cancel_run`,
`adopt_run` and config writes wait in the studio's **Approvals** panel. The panel shows the exact batch scripts,
GPU-hours and diffs, and nothing happens until you click Approve. Claude's tool call waits up to 4 minutes, then
picks up the outcome with `get_approval`. The token on disk can ask for these actions, but it can't approve them;
only your browser session can.

**Budgets on the HPC side.** Optional limits in `remote.yaml`, enforced by `submit`:

```bash
credit remote-setup --max-gpu-hours-per-plan 200 --max-gpu-hours-per-day 1000
```

A plan over the per-plan limit needs you to type its GPU-hours in the studio. The daily limit can't be overridden.

**With the default in-process session** there is no shared socket to protect: other processes reach the cluster only
through the studio's narrow `credit.remote` verbs, authenticated with the token in `$CREDIT_MCP_HOME/token`
(CONTRACTS.md, "Residual risks").

**With `--openssh`, make credit-mcp the model's only route to HPC.** While the SSH login is open, any process running
as you can use it, including Claude Code's own Bash tool. In the project's `.claude/settings.local.json`:
- Deny `Bash(ssh *)`, `scp`, `rsync` and `sftp`, plus `Read(~/.ssh/**)` and the control socket.
- Turn on the sandbox, with `*.hpc.ucar.edu` in `sandbox.network.deniedDomains`.
- Put the tools that write or spend in `ask`: `start_run`, `cancel_run`, `edit_config`, and so on.

MCP servers run outside the sandbox, so credit-mcp keeps working while the model's shell can't reach the cluster.

**On the HPC side, `~/.credit/remote.yaml` narrows what `credit.remote` serves:**

```yaml
roots: [/glade/work/$USER/CREDIT_runs]   # only these folders can be read, listed or written
redact: true                             # mask tokens, keys and passwords in text sent back
audit: true                              # one line per call in ~/.credit/audit.jsonl
```

The policy is read from your real home directory, so environment variables can't widen or skip it. Hidden files are
always refused. Text that still contains a `«redacted»` placeholder can't be written back, so secrets in a config
can't be erased by an edit.

## Settings

`$CREDIT_MCP_HOME` (default `~/.credit-mcp`) holds:
- `config.yaml`: hosts and options (`transport: inproc | ssh | local`)
- `cache.sqlite`
- `token`: mode 0600
- `known_hosts`: host keys you trusted in the Connect dialog, mode 0600
- `studio.json`: the running studio's URL and pid, mode 0600, only while it runs

## Development

```bash
uv venv --python 3.12 .venv
```

```bash
uv pip install --python .venv/bin/python -e ".[dev]"
```

```bash
.venv/bin/python -m pytest -o addopts=""
```

- **`tests/integration`** runs the real `credit.remote` from the sibling `cmd/miles-credit` checkout, using its
  `local` scheduler and a fake trainer.
- **`tests/faces`** covers the MCP and HTTP faces, both against a fake service and against the real core with a
  fake HPC.
- The fake HPC (`credit_mcp.core.fake`, used by `tests/core` and `tests/faces`) runs the real `credit.remote` verbs
  in-process over a real on-disk layout, faking only the scheduler, the clock and the torch-only verbs (`check`,
  `components`, `build_config`). It needs miles-credit: installed, or checked out at `../miles-credit` (or
  `$CREDIT_MILES_CREDIT`).
