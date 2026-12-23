# credit-mcp — interface contracts

This file is the source of truth for the laptop side of credit-mcp: settings, transports, the cache and its
processes, local events, the MCP surface, CREDIT Studio's HTTP API, approvals, the bridge to the GUI, guides and
self-sandboxing.

The HPC side, the `credit.remote` protocol and everything it reads and writes (the ledger, `run.json`, events, run
state, path scope, the policy file and budgets, cursors and every verb), is specified in miles-credit, in
[`docs/source/remote-protocol.md`](../miles-credit/docs/source/remote-protocol.md) (branch `cmd/mcp-support`).
References below to "the protocol reference, 'X'" name a section of that page.

The parts:

- **HPC side** (`cmd/miles-credit`): `credit/runs.py`, `credit/events.py`, `credit/remote/`, and the batch-script
  and ledger code in `credit/cli/`.
- **Core** (`src/credit_mcp/core/`): transports, cache, sync, follow, health, planner, `Service`.
- **Faces** (`src/credit_mcp/faces/`): the MCP server, the JSON API, SSE, and the `credit-studio` and `credit-mcp`
  entry points.

Typed versions of the laptop-side shapes are in `src/credit_mcp/models.py`; `ServiceError` and the approval actions
are in `src/credit_mcp/service_api.py`. Those two files and this one are owned by the orchestrator: if you need a
change, say so in your report instead of editing them. See `DESIGN.md` for the reasoning behind everything here;
where a name differs, this file wins.

## Conventions

- Timestamps are ISO-8601 UTC with a `Z` suffix and millisecond precision: `2026-10-30T15:32:07.412Z`.
- All JSON is UTF-8.
- **Non-finite numbers.** Models serialize NaN and ±Inf as the strings `"NaN"`, `"Infinity"` and `"-Infinity"`
  (`ser_json_inf_nan="strings"`), as `credit.remote` does (protocol reference, "Non-finite numbers"). That holds
  for the JSON API, SSE and the cache. In MCP `structuredContent` they are `null` instead, because the SDK client
  validates it against the `number` output schemas; text summaries say "nan".

## Settings

`$CREDIT_MCP_HOME` (default `~/.credit-mcp`) holds:

```
config.yaml       hosts (below) and options
cache.sqlite      the cache (WAL mode)
token             the bearer token for the HTTP faces (created with mode 0600 if missing; the directory is 0700)
owner.lock        held by the owner process (see "Processes and ownership")
studio.json       written by a running CREDIT Studio (see "Delegation to the studio")
known_hosts       host keys of inproc hosts (0600)
tmp/              TMPDIR inside the sandbox (0700)
```

```yaml
default_host: casper
hosts:
  casper:
    transport: inproc               # inproc | ssh | local
    ssh: user@casper.hpc.ucar.edu   # alias or user@host[:port] (inproc needs user@host)
    python: /glade/u/home/u/.conda/envs/credit/bin/python
    env: {}                         # extra env for remote verbs (e.g. CREDIT_HOME for tests)
    connect_timeout_s: 20
  derecho:
    transport: ssh                  # OpenSSH, opt-in
    ssh: derecho
    python: /abs/python
    control_persist: 8h
    connect_timeout_s: 20
  laptop:
    transport: local
    python: /abs/python             # an interpreter that can import credit
    env: {PYTHONPATH: /abs/cmd/miles-credit}
options:
  sync_queued_every_s: 300
  follow_interval_s: 2
  plan_ttl_s: 1800
  studio_port: 8765                 # optional: a studio port other than the default
```

A profile with no `transport` is `ssh` when it has `ssh:` and `local` otherwise, so profiles written before the
in-process transport keep working.

**Construction.** `credit_mcp.core.service.Service(home: Path | None = None, …)`. With `home=None` it reads
`$CREDIT_MCP_HOME`, falling back to `~/.credit-mcp`. `credit_mcp.core.settings` exports `load_settings`,
`ensure_token` and `HostProfile`; the faces' `cli.py` imports them.

## Transports

A host profile's `transport` is one of:

### inproc

The default for new SSH hosts (`credit-mcp add-host`). An `asyncssh` connection held in memory by the studio. There
is no ControlMaster socket, and nothing is written to disk except `$CREDIT_MCP_HOME/known_hosts`. Only the studio
logs in (see "Logging in to an inproc host"); other processes reach the host through the studio (see "Delegation
to the studio"). `connection_status` is `connected` (with `master_age_s` = the session's age) or `needs_login`.

### ssh (OpenSSH)

The trial mechanism, opt-in only (`credit-mcp add-host --openssh`), with a warning that any same-user process can
use the socket. `doctor` recommends switching such profiles to `inproc`.

- **Every verb:**
  `ssh -T -o BatchMode=yes -o ControlMaster=no -o ControlPath=<path> -o ConnectTimeout=<connect_timeout_s> -o ServerAliveInterval=15 -o ServerAliveCountMax=3 <ssh> <python> -P -m credit.remote <verb>`,
  with env assignments prepended through `env K=V …`.
- **The ControlPath** is the user's own master when one is configured (`controlpath` from `ssh -G <alias>`, if set
  and not `none`), otherwise `/tmp/credit-mcp-<uid>/%C` in a 0700 directory (macOS caps socket paths at 104 bytes).
- **MCP never handles credentials.** Verbs ride an existing master or key-based auth and fail fast otherwise; core
  then reports `needs_login` with the exact `login_command` the user can run in a terminal to open the master:
  `ssh -o ControlMaster=yes -o ControlPath=… -o ControlPersist=<control_persist> -fN <ssh>`. Only that command
  uses `ControlMaster=yes`.
- **Connection status:** `ssh -O check -o ControlPath=… <ssh>`.

### local

Runs `<python> -P -m credit.remote <verb>` as a subprocess on this machine.

### Calling credit.remote

- Core shell-quotes every argument it sends over SSH, writes the request to stdin, and takes the last
  `\x1eCREDIT\x1e` line of stdout (for `follow`, every such line); everything else is ignored (protocol reference,
  "Invoking credit.remote").
- Light verbs time out after 120 s, the heavy ones (`check`, `components`, `build_config`, `docs`, `render`) after
  900 s. `submit`'s timeout is `60 + 130 × len(jobs)` s, since each `qsub`/`sbatch` may take up to 120 s.
- A crashed module (no response line) and network failures are `unreachable`; a missing session is `needs_login`.

## Processes and ownership

Claude's stdio `credit-mcp` and `credit-studio` may run at the same time.

- **One owner.** The process that holds `flock` on `$CREDIT_MCP_HOME/owner.lock` is the owner. Only the owner runs
  follow channels and background syncs. The first process started takes the lock; a later one runs as a non-owner.
- **The studio takes ownership.** A lone stdio owner can't log in an `inproc` host (it has no UI), so when that
  owner has `inproc` hosts and no session, and a live studio appears, it releases the lock (checked every 2 s).
  While a studio is live, non-studio processes don't retry the lock; the studio retries every 1 s. Otherwise, when
  the owner exits, a non-owner retries every 10 s and takes over.
- **Both** may run on-demand syncs; event dedupe makes overlap harmless.
- **The cache** is SQLite in WAL mode with `busy_timeout=5000`. Writes use `BEGIN IMMEDIATE`. Event `seq` is an
  `INTEGER PRIMARY KEY AUTOINCREMENT`. Remote events are stored with `UNIQUE(run_id, file, off)`, so overlapping
  sync and follow deliveries dedupe.
- **Cross-process delivery.** `subscribe` in any process polls the cache for `seq > last` every 0.5 s, in addition
  to in-process wakeups. That's how events written by the owner reach a non-owner's subscribers.

## Sync and follow

How core uses `sync` and `follow` (protocol reference, "sync", "follow" and "Cursors"):

- **Progress volume.** `progress: "latest"` for the first sight of a run and for runs not refreshed for over an
  hour (charts then come from `history`); `"all"` otherwise. The call that reads the ledger always uses `latest`,
  so a request mixing both kinds is split in two. `RunDelta.more` is honoured by looping on those runs with their
  new cursors.
- **Sites.** Profiles whose `hello.credit_home` realpaths and `hello.user` match form a *site* (a shared GLADE home).
  The ledger is synced once per site, through the first connected profile. A run's `host` is the profile that first
  discovered it; any profile in the same site may serve that run's verbs.
- **Cursors.** Core merges a delta's cursor into the stored one by taking the max per key, except that a part whose
  delta carries `csv.reset` or `logs[k].reset` is stored as it is. A reset is accepted only if the delta's CSV
  `mtime` (or the log's size and path) isn't older than what is stored; a changed log path is a new log identity.
- **Pending CSV.** If a delta has `csv_pending`, core resyncs that run about 3 s later, *even if the run is
  terminal*.
- **Finalization.** A run is *finalized* after a sync in which all its jobs are terminal and `csv_pending` is false.
  From then on, core ignores the CSV and log parts of its deltas, so a later run reusing the `save_loc` can't
  overwrite a finished run's history.
- **Follow channels.** A run is synced before its follow channel opens or reopens. Only explicit `run_ids` open
  follow channels: `subscribe(run_ids=None, …)` (all runs) never does.
- **Queued runs** sync every `options.sync_queued_every_s`; finished runs aren't synced again.
- **After a `submit` timeout or `unreachable`**, core syncs the run before allowing another `start_run` of the same
  plan. If the run now exists, it returns the run's snapshot.

## Run state and health

Core derives a run's state with the shared rules (protocol reference, "Run state"), on top of the cached events,
jobs and scheduler states, and adds:

- **`planned`** for a plan that hasn't been started.
- **The job view** applies the same terminal-marker override as the run state: a job with an exit or signal marker
  is `finished`, whatever a cached scheduler state says.
- **Health flags** `ok | stalled | lost | nan | diverging | walltime_risk`. `lost` requires a `process.started`
  event in the current job.
- **Submit problems.** A partial submit is reported in `RunSnapshot.error` as `{"code": "partial_submit", …}`, and
  refused jobs as submit errors.
- **`RunSnapshot.parent_run_id`** names the run a resumed run continues.
- **`RunSnapshot.epoch_tail`** is `{metric, epochs, values}`: the last 50 values of the loss `best` is judged on
  (`valid_loss`, else the first `valid_*loss*` column with a number), oldest first, for sparklines. It ends at
  `latest_epoch`, so a `train.epoch` row the CSV hasn't caught up with is in it. A value is null where the row has
  no number, and NaN stays NaN. It's null for runs that aren't `train` and runs with no validation loss yet.
- **`RunSnapshot.rollout`** is `RolloutProgress {inits_done, inits_total, last_init, first_init, last_init_planned,
  steps_per_init, checkpoint, checkpoint_epoch, at}`, from the run's latest `rollout.progress` event (protocol
  reference, "rollout.progress"): `last_init` is its `init` (the last forecast written), `first_init` and
  `last_init_planned` its `init_range`, `at` its time. When the event has no `checkpoint_epoch`, it's the epoch of the
  newest `checkpoint.saved` of that path by any run on the host at or before the rollout's `process.started`. It's
  null for `train` and `preprocess` runs and for rollouts that haven't reported (older CREDIT). A rollout's `detail`
  says "Running · 12 of 30 inits written" (and "Completed · 30 of 30 inits written"), and MCP tool results say the
  same in their text.
- **`Finding.config_key`** is the dotted config key a `diagnose_run` finding's fix changes, when it points at one
  (CUDA OOM: `trainer.train_batch_size`; walltime: `trainer.num_epoch`; DataLoader hang or killed worker:
  `trainer.thread_workers`; checkpoint not found: `trainer.load_weights`), else null.
- **Re-deriving old snapshots.** A stored snapshot of a finished run that lacks a `RunSnapshot` field (stored by an
  older version) is derived again from the cache by `list_runs` and stored, instead of served as it is. A finished
  run isn't synced again, so otherwise it would never get the new field.
- **Stale fallbacks.** Reads fall back to stale cached data on `needs_login`, `unreachable`, or a crashed or
  `internal` verb. Other errors raise. `Logs` and `Outputs` carry `stale`.

## Local events

The bus, SSE (`GET /events`) and MCP subscriptions carry local events:

```json
{"seq": 1042, "run_id": "train-…", "host": "casper", "ts": "…", "type": "train.progress",
 "src": {...}, "data": {...}}
```

- **`seq`** is a laptop-local monotonic integer, stored in the cache. It is the SSE `id` and the MCP event cursor.
- **Remote events** are passed through with their `type` (protocol reference, "Event types"): `train.progress`
  for training, `rollout.progress {inits_done, inits_total, init, init_range, steps_per_init, checkpoint,
  checkpoint_epoch}` for a rollout, and so on. A client that filters `GET /events?types=` names the ones it wants.
- **Synthetic types** core adds:

  | type | data |
  |---|---|
  | `run.added` | `{}` |
  | `run.updated` | `{state, health, as_of, detail}`, when a snapshot's state, health, progress, latest epoch or rollout progress changes |
  | `sync.completed` | `{host, as_of, runs}` |
  | `connection.changed` | `{host, status}`; status is `connected \| reconnecting \| needs_login \| unreachable \| closed \| local` |
  | `log.appended` | `{job_key, text, path, start, offset}` (see "Log offsets") |
  | `log.frame` | `{job_key, frame}` |
  | `csv.rows` | `{columns, rows, first_row, reset}` |
  | `approval.requested`, `approval.decided`, `approval.finished` | local, `run_id` null (see "Approvals") |
  | `studio.show` | `{run_id, save_loc, tab, note}` (see "Pointing the user at something") |
  | `studio.guide` | the whole `GuideState` (see "Guides") |

### Log offsets

- `Logs.offset` (`GET /api/runs/{id}/logs`) is the remote `logs` verb's `offset`: the byte offset after the last
  complete line. It's null for a `grep` read, and when the host doesn't send one.
- In `log.appended`, `offset` is the byte offset after `text`, and `start` is where its bytes begin, or null when
  they don't follow the previous append of the same file (a reset, a cut, another file). Lines collapsed from tqdm
  frames advance the file without adding text, so one append's `start` can be past the previous one's `offset`.
- **Readers that fetched the log** drop an append whose `offset` ≤ the read's `offset`, keep one whose `start` ≥ it,
  and only fall back to matching text for an append that straddles it.

## Identifiers

- **Runs** are addressed by `run_id` alone. It's globally unique, and core knows each run's host.
- **Event cursors** are local `seq` values.
- **Plans** are addressed by `plan_id`: `plan-<12 hex>`, held in the cache for `options.plan_ttl_s`.
- **Approvals** are addressed by `approval_id`: `appr-<12 hex>`.

## Errors

A `ServiceError` has `code`, `message`, `fix` and `data`. `code` is a `credit.remote` error code (protocol
reference, "Error codes", with its `data`, such as a plan error's `data.field` or a budget refusal's `data.kind`)
or a laptop-side code:

- **`needs_login`**: no live session. `data = {"host": <profile name>, "login_command": <exact command> | null,
  "login_hint": …}`. For an `inproc` host `login_command` is null and
  `login_hint = "Open CREDIT Studio (run: credit-studio) and connect to <host>"`.
- **`unreachable`**: the host or the module didn't answer.
- **`plan_expired`**, **`unknown_host`**, **`unknown_run`**.
- **`needs_studio`**: approvals, activity and guides need a running CREDIT Studio.
- **`approval_pending`**: nobody has decided yet; `data.approval_id` and `approve_url`.
- **`approval_required`** (HTTP 403): the endpoint is for a browser session only.

## MCP surface

- **Plans.** `plan_run` and `resume_run` (`options.resume_from`) return a `Plan` with `plan_id`, the scripts, chain,
  GPU-hour estimate and `budget` (`PlanBudget {per_plan, per_day, used_24h, over_plan, over_day}`, worked out from
  `hello.policy` when it was planned, so Claude and the studio say the same thing before HPC refuses). `created_by`
  is sent only to `submit`.
- **Starting.** `start_run(plan_id)` goes through an approval (see "Approvals"). No tool result lists `start_run` in
  its `next` hints.
- **`plot_fields`** is annotated as writing files, not spending; the remote `render` verb currently returns
  `unsupported`. `convert_config` approvals fail while the remote `convert` verb is unsupported.
- **Examples.** `Service.read_example(name, host=None) -> str` is backed by the remote `examples {name}` verb and
  serves the resource `credit://examples/{name}`.
- **Subscriptions.** Subscriptions to run sub-resources match by URI *without the query*; the faces publish
  `resources/updated` for every exact URI a client subscribed to, query included.
- **`epoch_tail`** is left out (null) of MCP tool results, as they cut `latest_epoch` to its headline columns;
  `get_run_metrics` has every row. The HTTP API (`GET /api/runs`, `GET /api/runs/{id}`) has it.
- **The bridge tools** `get_studio_context` and `show_in_studio`, and `guide_user`, are described under "Activity
  log and focus" and "Guides".

## CREDIT Studio HTTP API

### Authentication

Two kinds:

- **`bearer`**: `Authorization: Bearer <token>`, the token in `$CREDIT_MCP_HOME/token` (other credit-mcp processes,
  `/mcp`). The token is never logged or echoed, is compared with `hmac.compare_digest`, and is never accepted in a
  URL or as a cookie.
- **`session`**: the browser. `/login?t=<one-time code>` redeems a login code (in memory, single use, 10 min) and
  sets the cookie `credit_studio` (HttpOnly, SameSite=Strict, Path=/) holding a random session id with a 7-day
  lifetime that lives only in the studio process. A valid session cookie wins when both are sent. EventSource uses
  the cookie.

`/login?t=` answers `200` with a small page that moves on to `/` (`<meta http-equiv="refresh">`, no script,
`Cache-Control: no-store`), not a redirect. A redirect makes `/` part of the navigation that opened the link, and
when that came from another site the `SameSite=Strict` cookie isn't sent on it; the page's own navigation is
same-site.

**Login codes come only from the studio's terminal or an existing session**: the start-up line on stdout, pressing
Enter in that terminal, or `POST /api/login-link` from a session. A code makes a session, and a session can approve,
so the token can't get one. `credit-mcp studio-link` only explains this. The other way to a session is an HPC login
(see "Logging in to CREDIT Studio").

Links people open use `localhost` (the start-up line, `/api/login-link`, `approve_url`, `show_in_studio`), so the
cookie is always set for, and sent to, the same name; the desktop app's Browser pane opens only localhost URLs.
`studio.json` keeps `127.0.0.1`: other processes connect by address.

**Requests rejected:** any request whose `Host` is not `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`,
and any request with an `Origin` other than that host. Everything needs one of the two kinds except `/healthz`,
`/login`, `/api/session*` and the GUI's static files (`/`, `/favicon.svg`, `/assets/*`), which hold no data: the GUI
shows its login page when `/api` answers 401. Without a built GUI, `/` answers 401 with how to log in.

**Session only** (403 `approval_required` otherwise):

- `POST /api/approvals/{id}/approve|reject` (body `{confirm_gpu_hours?}`)
- the login, continue and logout endpoints of `inproc` hosts
- `POST /api/plans/{plan_id}/start`
- `POST /api/runs/{run_id}/cancel`
- config writes: `POST /api/configs/edit` with `write`, `POST /api/configs/copy-template`,
  `POST /api/configs/convert`
- `POST /api/login-link`, `PUT /api/studio/focus`, `POST /api/studio/guide/pop`

Adopting a run and creating a config have no HTTP endpoint; they go through an MCP tool and its approval.

### Starting a plan

`POST /api/plans/{plan_id}/start` takes an optional body `{"confirm_gpu_hours": number}`. The number is what a
person typed, and it's passed to `submit` for a plan over the per-plan budget; HPC accepts it when it's at least the
estimate. The GUI asks for the estimate rounded up to hundredths.

### Logging in to an inproc host

Only the studio can log in to an `inproc` host. It relays keyboard-interactive prompts (password and Duo) to the
Connect dialog.

- `POST /api/hosts/{host}/login` → `{"login_id", "state", "prompts": [{"prompt", "echo"}], "instructions",
  "host_key": {"fingerprint", "type"}|null}`. `state` is one of `prompt | confirm_host_key | connected | failed`.
- `POST /api/hosts/{host}/login/{login_id}` with `{"responses": [str]}` or `{"trust_host_key": true}` → the same
  shape.
- `POST /api/hosts/{host}/logout` closes the connection.
- **Host keys** are trust-on-first-use with explicit confirmation, confirmed before the first credential prompt,
  and stored in `$CREDIT_MCP_HOME/known_hosts` (0600). A changed key fails the login with a clear error and is never
  auto-accepted.
- **Credentials are never logged, stored, echoed, or put in an exception message.**
- **A login id expires** after 5 minutes, or after one failure.
- Login is allowed in the owner or the studio. Anywhere else it raises `unsupported` ("log in from CREDIT Studio").

### Logging in to CREDIT Studio

A browser without a session can get one by logging in to an `inproc` host from the studio's login page: the same
prompts as Connect, with no link and no terminal. No auth is needed for these:

- `GET /api/session` → `{"logged_in": bool, "hosts": [inproc host names]}`.
- `POST /api/session/{host}/login`, then `POST /api/session/{host}/login/{login_id}` with `{"responses": [str]}` →
  the same steps as "Logging in to an inproc host". The step that ends `connected` sets the session cookie.

What makes this safe without a session:

- **It always asks.** A fresh login runs a new SSH authentication even when the host is already connected; that
  open session is no shortcut. A session is set only when the host asked for credentials in this login and accepted
  them; a server that lets the login in without asking logs no browser in (`failed`). So the token on disk, or
  anything else on this machine, can't make a session without the person's password and Duo.
- **It never trusts a new host key.** A first-seen key fails the login before any credential is sent; the first
  connection to a host goes through the one-time link and Connect, where the person checks the fingerprint.
- **It can't touch the studio's own Connect.** Its continue endpoint answers only fresh logins (404 otherwise), and a
  fresh login supersedes only other fresh ones.
- When it succeeds and the host had no session, the new SSH connection becomes the host's session (one step logs in
  to both); otherwise the existing session stays and the new connection is closed.

### Delegation to the studio

- **The discovery file.** While serving, the studio writes `$CREDIT_MCP_HOME/studio.json` `{"url", "pid",
  "started"}` (0600), and removes it on exit. It is never read for sandbox policy.
- **`POST /api/remote/{host}`** with `{"verb", "request", "timeout_s"}` runs one `credit.remote` verb over the
  studio's session and returns the remote response object unchanged. It accepts verbs matching
  `^[a-z][a-z0-9_]{0,63}$`, refuses `follow` (only the owner follows), and caps `timeout_s` at 4 h. It refuses the
  verbs that change HPC state (`submit`, `cancel`, `write`, `adopt`, and `build_config` with `write`, which HPC
  refuses anyway) for everyone: those go through an approval.
- **A stdio `credit-mcp` with an `inproc` host never opens SSH itself.** If `studio.json` names a live studio, it
  sends its verbs there with the bearer token. Otherwise every HPC-bound call returns `needs_login` with the
  `login_hint`.

## Approvals

These actions need a person's OK, enforced by our code rather than by client `ask` rules: `start_run`,
`cancel_run`, `adopt_run`, and the config writes `edit_config` (with `write`), `create_config` (with `write`),
`copy_template` and `convert_config` (`service_api.APPROVAL_ACTIONS`, from `models.ApprovalAction`).

- **For an `inproc` host** the person approves in CREDIT Studio's browser tab. The MCP tool queues an approval and
  waits up to 240 s with progress notifications every 5 s. If no one has decided by then, it returns
  `approval_pending` with `data.approval_id` and `approve_url`, and `get_approval(approval_id, wait_s)` picks it up
  later. There's no in-chat form for `inproc` because the token on disk can call the studio, so anything holding
  it could fake one.
- **For `ssh`/`local` hosts** the in-chat elicitation form is used ("Submit N job(s), ~X GPU-hours, to <target>?"
  for `start_run`). A client without forms falls back to a studio approval.
- **A resolver's routing marker is never consent.** The SDK wraps a non-`Elicit` resolver value as an
  `AcceptedElicitation`. `_route()` unwraps it, and `_accepted()` is true only for a filled-in form with
  `confirm: true`. Nothing relies on the host's own per-tool approval.

**Approvals live only in the studio process's memory**, because a cache table is something any same-user process
can write.

- **Asking.** A process that isn't the studio asks with `POST /api/approvals` `{action, args, requested_by}` (bearer
  or session), and polls `GET /api/approvals/{id}`. Without a running studio the code is `needs_studio`.
  `GET /api/approvals[?states=]` and `GET /api/approvals/{id}` accept either kind of auth.
- **Allowed arguments** are listed per action in `APPROVAL_ARGS`, and `confirm_gpu_hours` is never one of them. A
  retried identical request joins the pending one.
- **Fields:** `approval_id`, `action`, `host`, `args`, `summary`, `state`, `requested_by`, `created_at`,
  `expires_at` (1 h, or the plan's expiry), `decided_at`, `decided_by`, `result`, `error`, and `approve_url`
  (read-only).
- **States:** `pending` → `running` → `done` | `failed`; also `rejected` and `expired`. Pending approvals end with
  the studio.
- **The summary is built by the studio**: the plan (scripts, target, GPU-hours, the host's budgets), the edit diff
  (a `write=false` preview), and the run's live jobs. It is never taken from the model's words.
- **A pin**, kept in the studio and never shown, records what must still hold when the person approves:
  - for `start_run`, the plan's `request`, `config_sha256` and `scripts_sha256`. Each shown script must hash to its
    `scripts_sha256`, and HPC re-plans the request and compares. If the stored plan changed since, the approval
    fails with `conflict` and nothing is submitted;
  - for `edit_config`, the shown file's sha256, sent as `if_sha256`.
- **Over budget.** Only a per-plan refusal (`over_budget` with `data.kind == "per_plan"`) goes back to `pending`, for
  the person to type the GPU-hours. A daily-limit refusal, or one where the GPU-hours can't be estimated, fails the
  approval. The budgets themselves are enforced on HPC (protocol reference, "Budget checks").

## Activity log and focus

CREDIT Studio and the agents learn about each other through the studio.

- **Activity log.** The studio keeps an `activity` table in its cache: `ActivityEntry {id, at, actor, kind, text,
  run_id, save_loc, path, host, data, count}`, the newest 2,000. Only the studio process writes it; other processes
  go through its HTTP API.
  - **`actor`** is `user` for the browser session and `agent` for the token. The studio sets it from the
    authentication; the body can't choose.
  - **The studio logs a session's successful actions itself:** `approval.decided`, `run.started`, `run.cancelled`,
    `run.adopted`, `config.saved`, `config.created`, `template.copied`, `config.converted`, `studio.login`, `host.connected`,
    `host.disconnected`, `sync`.
  - **`POST /api/activity`** adds an entry `{kind, text, key?, run_id?, save_loc?, path?, host?, data?}`. A session
    may send `view`, `draft`, `draft.discarded`, `log.search`, `cli.copied` and `prompt.copied`; the token only
    `tool`. `text` is at most 300 characters and `data` at most 8 KiB of JSON. The reply is `{id, unseen,
    latest_user, latest_text}`.
  - **Coalescing:** an entry with the same actor and `key` as the newest entry, within 15 minutes, bumps that entry's
    `count`, `at`, `text` and `data` instead of adding a row. It never bumps an entry an agent has already read.
  - **`GET /api/activity?limit=&before=`** returns `ActivityPage {entries (newest first), seen_up_to}`.
- **Seen cursor.** `kv['activity.seen']` is the newest user entry an agent has read.
  - **`GET /api/studio/context?mark_seen=1&limit=30`** returns `StudioContext {studio, gui_open, focus, activity,
    unseen, more, seen_up_to, guide}`, where `activity` is the user's entries after the cursor, oldest first. It
    moves the cursor past them unless `mark_seen=0`, and never when the browser session asks.
  - **Without a running studio**, a non-studio process answers `studio: false`, and recording does nothing.
- **Focus.** `PUT /api/studio/focus` (session only) sets `StudioFocus {route, view, save_loc, run_id, tab,
  config_path, draft_ops, visible}`. The studio holds it in memory with `updated_at`. `gui_open` means the focus is
  `visible` and less than 75 s old.
- **MCP.**
  - `get_studio_context` is read-only; its text says where the user is, their unsaved edits and what they did.
    `untrusted_fields` covers `focus`, `activity[].text` and `activity[].data`.
  - **Every tool call is logged** as an `agent` entry: the tool, plus its id-like scalar arguments (never configs,
    ops or notes).
  - **When the user has unread entries newer than the last hint**, the result gets one extra text block:
    `[CREDIT Studio: the user did N things in the GUI since you last looked (latest: …). Call get_studio_context to
    catch up.]`.

### Pointing the user at something

`POST /api/studio/show` `{run_id?, save_loc?, tab?, note}` (the MCP tool `show_in_studio`) emits a `studio.show`
event `{run_id, save_loc, tab, note}`:

- The note is whitespace-collapsed and at most 500 characters.
- The `tab` is one of `setup`, `training`, `testing`, `inference` or `files`. The tabs before these are still
  accepted and mapped (`monitor` and `launch` → `training`, `config` → `setup`, `results` → `inference`); the event
  carries the new name.
- A `run_id` must be known (`unknown_run`).
- The reply is `{shown, gui_open, studio_url}`. With no studio running, a non-studio process gets `needs_studio`.

## Guides

Claude can set a stack of GUI elements for the user to click.

- **`GuideState {steps, done, skipped, stopped}`**, where `steps` are `GuideStep {id, target, note, save_loc,
  run_id}` with the top (next to click) first. CREDIT Studio holds it in memory; other processes use its HTTP API.
  Every change emits `studio.guide` with the whole state.
- **Targets.** A target is either in `GUIDE_FIXED_TARGETS` (models.py) or matches `experiment`,
  `tab:<setup|training|testing|inference|files>`, `field:<dotted.path>`, `approval:appr-<hex>` or
  `button:connect:<host>` (`GUIDE_PATTERNS`). Anything else is `bad_request`. The GUI marks each element with
  `data-guide="<target>"`.
  - `tab:monitor`, `tab:config`, `tab:launch` and `tab:results` are mapped to the new tabs as for "Pointing the user
    at something", and the step carries the new name.
  - `button:launch` is a stage's action button (Start training, Resume, Roll out, …). It opens the launch dialog,
    which holds `panel:plan` and `button:submit`, so a guide to those starts with `button:launch`.
  - An `experiment` step needs a `save_loc` or a `run_id`.
  - A `run_id` must be known (`unknown_run`), and it fills in `save_loc`.
  - Notes are whitespace-collapsed and at most 200 characters. A guide holds at most `GUIDE_MAX_STEPS` (12) steps.
- **HTTP.**
  - `GET /api/studio/guide` returns the state.
  - `PUT /api/studio/guide {steps, mode}`: `replace` (the default) starts over, `push` puts the new steps on top,
    and no steps clears the guide.
  - `POST /api/studio/guide/pop {id, how: clicked|skipped}` is session only. It pops only when `id` is the top, and
    logs `guide.clicked` or `guide.skipped` as a user activity entry.
  - `DELETE /api/studio/guide` clears it. From the session it sets `stopped` and logs `guide.stopped`.
- **MCP.** `guide_user(steps, mode)` sets it; its description lists the targets. `StudioContext.guide` carries the
  state while one is set or just finished, and `get_studio_context` says which step the user is on.

## Self-sandboxing

- **Who.** `credit-mcp serve` (and bare `credit-mcp`) and `credit-studio` call `core.sandbox.ensure_sandboxed`
  right after parsing arguments. The CLI module imports only the standard library, and `core.sandbox` adds only
  yaml, so no other dependency loads before confinement. The other CLI commands (`doctor`, `hosts`, `add-host`,
  `studio-link`) are short, run by the user, and are not sandboxed.
- **How.** They re-execute `python -P -c "from credit_mcp.faces.cli import <entry>; <entry>()" <args>` under
  `/usr/bin/sandbox-exec -p <profile>` (macOS) or `bwrap` (Linux). `-P` keeps the working directory off `sys.path`.
- **The environment is an allow-list:** `USER LOGNAME PATH SHELL LANG LC_* TZ TERM NO_COLOR PYTHONPATH VIRTUAL_ENV
  CREDIT_*`, plus `SSH_AUTH_SOCK` in OpenSSH mode. On top of those:
  - `HOME` is set from the password database, not inherited
  - `TMPDIR=$CREDIT_MCP_HOME/tmp` (0700)
  - `PYTHONDONTWRITEBYTECODE=1`
  - `CREDIT_MCP_SANDBOX=seatbelt|bwrap`
- **Fail closed.** The process exits with code 2 and a message when:
  - the marker doesn't match the platform
  - after the re-exec, the process isn't confined by *our* profile. On macOS, `sandbox_check` must report a sandbox,
    and creating a file in `$HOME` must be refused. On Linux, `/` must be mounted read-only.
  - it is already inside another Seatbelt sandbox (macOS can't nest them)
  - a write root would contain the home folder (`CREDIT_MCP_HOME`, a `remote.yaml` root or `CREDIT_REMOTE_ALLOW` at
    or above `$HOME`)
  - `/tmp/credit-mcp-<uid>` (OpenSSH mode) isn't a private directory owned by the user
  - `sandbox-exec` or `bwrap` is missing, or the platform has neither

  `--no-sandbox` skips all of this, with a warning on stderr.
- **The sandbox can't write its own policy.** It is built from `config.yaml` (and `~/.credit/remote.yaml` for
  `local` hosts). Both are write-denied inside the sandbox, `known_hosts` is write-denied for `serve`, and
  `studio.json` is never read for policy. Only the unsandboxed `add-host` / `remote-setup` change the policy.
- **The macOS profile:**

  | | `serve` | `studio` |
  |---|---|---|
  | read under `$HOME` | the Python install, `sys.path`, the `credit_mcp` checkout, `$CREDIT_MCP_HOME` | same |
  | write | `$CREDIT_MCP_HOME` except `config.yaml` and `known_hosts`; `/dev/null`, `/dev/tty` | same, `known_hosts` allowed |
  | exec | `sys.executable` (and its resolved path) | same |
  | other processes | no signals, no process-info (self only) | same |
  | mach services | an allow-list: opendirectoryd, notifyd, logging, configd/DNS | same |
  | connect | DNS (mDNSResponder); loopback on 8765 and `options.studio_port` | the same, plus TCP to each `inproc` host's SSH port |
  | listen | — | the `--port` on loopback (any address with `--allow-remote`) |

  Also denied: other disks (`/Volumes`) and AppleEvents. A studio on a port `serve` can't reach prints a warning
  naming `options.studio_port`.
- **Additions by host type:**
  - `ssh` (OpenSSH opt-in):
    - read `~/.ssh`, and write `~/.ssh/known_hosts` but nothing else there (`config` can run commands)
    - write and connect to `/tmp/credit-mcp-<uid>`, and connect to `$SSH_AUTH_SOCK`
    - exec, signals and the network are unfiltered (ssh, ps, `/bin/sh` for ProxyJump)
  - `local`:
    - read all of `$HOME` except credential stores: `~/.ssh`, keychains, cloud CLIs, browser profiles, another
      `~/.credit-mcp` (each in both literal and resolved form)
    - write `~/.credit` (except `remote.yaml`), `~/.cache`, the `remote.yaml` roots and `CREDIT_REMOTE_ALLOW`
    - exec, signals and the network are unfiltered (the scheduler commands)
- **Linux (`bwrap`):**
  - a read-only `/`, and new pid, IPC and UTS namespaces (`--new-session` for `serve` only, so the studio keeps
    Ctrl-C)
  - fresh tmpfs over `$HOME`, `/tmp` and `/run/user/<uid>` (D-Bus, agents), and `docker.sock` masked
  - the readable paths under `$HOME` bound read-only, and the writable ones that exist bound read-write; the policy
    files are bound read-only on top
- **Known limits:**
  - Seatbelt can't match host names, so the studio may connect to port 22 on any address.
  - Reads outside `$HOME` (`/etc`, `/usr`, `/opt`, `/tmp`) aren't filtered.
  - On Linux, exec and connections aren't filtered, including abstract Unix sockets (X11).
  - launchd job submission through raw mach messages to launchd itself can't be denied without breaking the
    process.

## Residual risks

- **The studio token**, readable by same-user processes, grants `credit.remote` verbs through the studio. That is no
  shell, the verbs that change HPC state are refused (see "Delegation to the studio"), and HPC enforces budgets.
  This is the same reach the `/mcp` endpoint already has with that token. A token holder can still *ask* for
  anything, and read everything the verbs allow; it can't approve, spend, cancel or write.
- **`ssh`/`local` hosts** use an in-chat form, which a same-user process could answer itself by running its own MCP
  client.
- **A same-user process that can write `$CREDIT_MCP_HOME`** (an unsandboxed agent shell, say) can change host
  profiles and the cache. Self-sandboxing keeps credit-mcp's own processes from doing so; the host's shell is the
  user's to confine (DESIGN §10.8).
- **The `local` scheduler** has no budget (it spends no allocation).
- **Whoever drives the browser** that holds a session can do what the session can, approvals included. The login
  keeps the token and the pane's driver from *making* a session; once the person has logged in, a page they let
  someone else drive (an agent's browser pane, say) is theirs to watch.
