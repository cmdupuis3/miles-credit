# credit-mcp — design plan

Status: draft v2 · 2026-10-30. Revised for a laptop-hosted web app and pull-on-demand HPC access, after
reviewing the CREDIT Studio mock-up and InferStudio.
Scope: an MCP server that exposes CREDIT's API and workflows to LLM hosts (Claude Code, Claude Desktop, …), and
the local service the web app (`credit-gui`) runs on.

---

## 0. Summary

1. **Invert `credit ask`.** CREDIT stops embedding an LLM and instead *is embedded by* one: typed, scoped tools,
   browsable resources, and workflow prompts. The host brings the model, the shell, and the user's approvals.
2. **Nothing has to stay connected.**
   - Jobs queue and run for days on their own.
   - The app and the MCP server live on the laptop and reach HPC only through short SSH commands, when someone
     asks.
   - Close the laptop overnight. On the next start, the app logs in once and catches up.
   - There are no daemons on HPC and no long-lived connections.
3. **The HPC disk is the source of truth; the laptop keeps a cache.**
   - Every run has a folder on GLADE holding its own record: `run.json`, the job's own start/exit markers, and
     events.
   - A SQLite cache on the laptop lets the app open instantly with the last-known state, labeled with how old it is.
4. **Sync is one batched, cursor-based call.**
   - "Everything since these cursors" for every tracked run, plus one scheduler query covering all of their jobs.
   - A night or a week offline costs the same single round trip. Nothing is missed, because nothing depended on
     being connected.
5. **One local service, several faces.**
   - `credit-studio` on the laptop serves the web UI, a JSON API, MCP (HTTP and stdio), and a browser event stream.
   - All of them share one cache and one SSH session.
   - Live training curves (loss, error metrics, learning rate, gradient norm) come over one multiplexed SSH stream
     that runs only while the app is open (§5.5). Every other view is served from the cache.
6. **Plan → approve → start** for anything that spends allocation.
7. **Prerequisites in miles-credit:**
   - a public `credit.api` seam
   - a torch-free `credit.remote` JSON entry point
   - batch scripts that record their own start and exit
   - a run ledger

---

## 1. What `credit ask` becomes

| Today (`credit/cli/_ask.py`) | In the MCP world |
|---|---|
| `_CREDIT_SYSTEM_PROMPT`: CLI cheat-sheet, cluster facts, troubleshooting table, "healthy training" heuristics, chain math | Short server `instructions`, plus `credit://guide/{topic}` resources. Refresh stale bits on the way: it calls `predict:` the rollout block, but gen2 uses `inference:`. |
| `_AGENT_SYSTEM_PROMPT` | Prompts: `diagnose`, `new-experiment`, `babysit`, … (§6.3) |
| `_AGENT_TOOL_DEFS`: `read_file`, `list_files`, `bash` with a blocklist | **Dropped.** The substring blocklist over `shell=True` (`_common.py:285-318`) is easy to get around (`find . -delete`, `sed -i`, `python -c …`). It's replaced by typed, path-scoped tools whose scoping is enforced on the HPC side (§3.3). |
| `_collect_run_context` (config + `training_log.csv` tail + newest `credit_gen2.o*` in cwd) | `diagnose_run` and `credit://runs/{id}/…`, keyed to a recorded run instead of a guess. |
| Provider fallback chain | Gone. The mock-up's "Ask CREDIT" drawer can return later as a thin MCP *client* over the same tools. Meanwhile, Claude Desktop/Code connect to the same studio and see the same runs. |

Deprecation: `credit ask`/`credit agent` print setup instructions for a release, then the `ask`/`agent` extras go.

---

## 2. Constraints that shape the design

- **No standing infrastructure on HPC.**
  - Multi-day jobs sit in the queue, then run for days. Laptops sleep, and networks change.
  - The design may not depend on a daemon on a login node or on any connection staying up. That rules out
    Globus Compute (which `uxarray-mcp` uses), since it needs an always-on endpoint.
  - It also rules out InferStudio's model: the UI server runs inside a PBS job, so it dies at walltime. Its
    `job_status.py` exists only to warn about that.
- **Logins are expensive.** Each new SSH login to Casper/Derecho needs NCAR's 2FA approval. So the app logs in at
  most once per working session and reuses that connection (OpenSSH ControlMaster).
- **The scheduler forgets, and processes can't report their own death.**
  - `qstat -x` keeps finished jobs only for the server's history window.
  - A walltime kill, an OOM kill, or a `qdel` gives the Python process no chance to say what happened.
  - So batch scripts must record start and exit on GLADE themselves (§5.2).
- **Scheduler quirks** (learned in InferStudio's `inference/pbsJob.py`):
  - Casper's `qstat` on `PATH` is a caching wrapper that can be minutes behind, so use `/opt/pbs/bin/qstat`.
  - With `queue@server` (`casper@casper-pbs`, `main@desched1`), one login host can submit to and query both
    machines, which means one SSH session and one approval.
  - `qstat -f` gives `estimated.start_time` for queued jobs.
- **Data stays on GLADE.** Forecasts and checkpoints are gigabytes. Only rendered images, small arrays,
  summaries, and text cross the wire.
- **Cold start.**
  - Every `credit` call pays the torch import.
  - Status verbs run on every sync, so they must not import torch.
  - Heavy verbs (`check`, `plan`, `render`) are user-initiated, behind a spinner.
- **The current MCP protocol.** This means the 2026-07-28 revision, as implemented in `mcp` 2.1.1, the SDK that
  `uxarray-mcp` pins:
  - Servers can't send requests to clients. Elicitation is multi-round-trip: a tool returns `input_required` and
    the client retries.
  - Change notifications come only on a client-opened `subscriptions/listen` stream. They are fire-and-forget,
    can't be replayed, and carry no payload.
  - Tasks (`io.modelcontextprotocol/tasks`) and Apps (`io.modelcontextprotocol/ui`) are optional extensions.
  - None of this conflicts with the plan, because MCP clients only ever talk to the *local* studio.
- **CREDIT emits almost nothing structured today** (§5.1).

---

## 3. Architecture

```
 Laptop ───────────────────────────────────────────────────────────────────────
   Browser (credit-gui)                 Claude Code / Claude Desktop
        │ HTTP + SSE                         │ MCP: HTTP to the running studio, or stdio
        ▼                                    ▼
   ┌──────────────────────────────────────────────────────────────────┐
   │ credit-studio  (local Python service · 127.0.0.1 + token)         │
   │  faces: web UI · JSON API · MCP · SSE                             │
   │  core:  RunCache (SQLite, WAL) · SyncEngine · Planner · Hosts     │
   └─────────────────────────────────┬────────────────────────────────┘
                                     │ OpenSSH, one ControlMaster per host
                                     │ (one 2FA approval per working session)
 HPC login node ─────────────────────▼─────────────────────────────────────────
   <env>/bin/python -m credit.remote <verb>    short-lived · JSON in/out · no daemon
     hello · sync · follow · read · tail · check · plan · submit · cancel · render
          │ files                                  │ /opt/pbs/bin/{qsub,qstat,qdel}
          ▼                                        ▼ queue@server → Casper and Derecho
   GLADE                                        PBS / SLURM
     ~/.credit/runs/index.jsonl                 (run ledger: every run, however it was started)
     <save_loc>/.credit/runs/<run_id>/
        run.json  config.yml  scripts/  logs/  events/*.jsonl
          ▲ append
   Compute nodes: batch script (start/exit/TERM markers) + CREDIT process (EventSink, rank 0)
```

This reverses the mock-up's "serve the UI from the login node" recommendation without losing what motivated it.
Everything that needs GLADE or `qsub` still runs on HPC, just as short commands instead of a resident server.

### 3.1 Hosts and transports

A **host profile** holds:
- the SSH alias
- the absolute path to the CREDIT env's Python, so commands skip `conda activate`
- the scheduler endpoints (`casper@casper-pbs`, `main@desched1`)
- the default account

`transport: ssh | local`. Use `local` when the service itself runs on the login node, for example Claude Code
started on Casper, or a JupyterHub/OOD session. The remote verbs and the tools are identical either way. Hosted
inside OOD, the service would still die at walltime, but no run would notice, which is the difference from
InferStudio.

### 3.2 Login

> Trial mechanism only. A shared ControlMaster socket can be used by any process running as the user, so a wide
> release replaces it with an in-process session owned by the studio (§10.2).

- **Connect** starts `ssh -fN -o ControlMaster=yes -o ControlPersist=<hours> <host>` in a PTY and relays its
  prompts (password, 2FA choice) to a browser dialog. Nothing is stored.
- The web app and any stdio MCP instance use the same `ControlPath` socket, so one approval covers both.
- When the master has expired (the laptop slept past `ControlPersist`):
  - The app stays fully readable from the cache, with age labels.
  - Actions that need HPC show "Reconnect".
  - MCP tools return `needs_login` with instructions. MCP never handles credentials.

### 3.3 `credit.remote`: the HPC-side contract

- A fixed set of verbs, each taking JSON on stdin and writing JSON to stdout, with a `protocol` version
  negotiated by `hello`. This module is the security boundary:
  - Path scoping is enforced here, limited to run directories in the ledger and configs the user registered.
  - There is no arbitrary shell.
- `hello`, `sync`, `follow`, `read`, `tail`, and `cancel` import only the stdlib and `yaml`. `credit/__init__.py` is already
  import-free, so this is achievable.
- `check`, `plan`, and `render` load registries and torch, and are invoked only on demand.

### 3.4 Package layout

```
cmd/miles-credit   credit/api/      programmatic API used by the CLI, remote, and studio
                   credit/remote.py torch-free JSON verbs (HPC side)
                   credit/events.py EventSink (inside CREDIT processes)
cmd/credit-mcp     credit_mcp/core/   cache.py · sync.py · hosts.py · planner.py · runs.py
                   credit_mcp/faces/  mcp.py · api.py (JSON + OpenAPI) · sse.py · ui.py
                   credit_mcp/{tools,resources,prompts}/
                   entry points: `credit-studio` (UI + all faces), `credit-mcp` (stdio only)
cmd/credit-gui     web front end, built to static assets that faces/ui.py serves
```

`credit-mcp` imports only `credit.api` (for local planning/check when miles-credit is installed on the laptop)
and speaks `credit.remote` over the transport. Its dependencies (mcp, starlette/uvicorn) never enter the shared
HPC conda env.

---

## 4. Runs, sync, and freshness

### 4.1 The run record (on GLADE)

- `run.json` records:
  - kind (`preprocess | train | rollout | realtime | plot | score`)
  - who started it (`cli | mcp | gui`)
  - the target host and resources
  - the chain: job IDs, `depends_on`, and the scheduler server
  - a snapshot of the config hash
- `~/.credit/runs/index.jsonl` on HPC home is an append-only ledger that points at each run directory. It makes
  every run discoverable from any client:
  - runs started by `credit submit` on the command line
  - runs started from another laptop
  - runs started by a collaborator, if a shared ledger is wanted (§11)

### 4.2 Sync

One SSH exec of `credit.remote sync` with `{ledger_offset, runs: {run_id: cursor}}`. It:

1. reads new ledger lines
2. for each active run, reads new event lines, `run.json`, `training_log.csv` when its size or mtime changed,
   and log bytes past the stored offset
3. runs **one** `qstat -x -f -F json <all job ids>` per scheduler server (`squeue --json` / `sacct --json` on
   SLURM)
4. returns deltas and new cursors

The laptop applies them to the cache, derives state and health (§5.3), and publishes local events to the browser
and MCP subscribers. Sync is idempotent and resumable, so a dropped connection mid-sync just means doing it
again.

### 4.3 When to sync: query only when needed

| Trigger | Scope |
|---|---|
| App start, or reconnect | Ledger plus every run not yet in a final state |
| A run view opens, or a tool's `max_age_s` is exceeded | That run |
| App open and connected | Running runs stream over the follow channel (§5.5). Queued runs sync every 5 min and show PBS's estimated start. Finished runs never sync. |
| After submit, cancel, or resume | Targeted, immediately |
| App closed, laptop asleep | **Nothing.** Jobs keep running. Markers and events accumulate on GLADE until the next sync. |

**Follow channel.** While the app is open and any tracked run is running, one `credit.remote follow` process per
host streams new events over the existing SSH master (§5.5). It ends when the app closes. It's the only
near-real-time path, and nothing depends on it: anything it would have delivered is still in the run directory
for the next sync.

### 4.4 Freshness is explicit

- Every snapshot carries `as_of` (the last successful sync) and `stale: bool`. The UI shows "updated 3 min ago",
  as the mock-up already does.
- Read tools take `max_age_s`: serve from the cache when it's fresh enough, otherwise sync.
- When HPC is unreachable, they return the cached snapshot marked stale and say so. They never fail just because
  the laptop is offline.

---

## 5. Events

### 5.1 What CREDIT emits today (surveyed 2026-10-30)

- **Training.**
  - Per-batch values exist only in a tqdm bar (`base_trainer.py:383-406`).
  - `training_log.csv` is rewritten once per epoch (`:716-746`), with no timing columns.
  - TensorBoard writes scalars once per epoch.
  - Log lines have no timestamps (`train_gen2.py:118-131`).
  - The trainer loop has no hooks.
- **Run state is never recorded.** Early stop (`base_trainer.py:790-795`), NaN prune
  (`trainer_gen2.py:541-546`), finish, and crash can only be told apart from log text.
- **Hang detection covers the first batch only** (`preflight.py:173-212`).
- **Writes aren't atomic.** Checkpoints and the CSV are written in place.
- **Rollout.** The writer logs "Saved:" even after a failed NetCDF write (`output_gen2.py:71-75`), and there is
  no manifest.
- **Submission.**
  - Job IDs are printed but never persisted (`_submit.py:748-758`).
  - Nothing polls the scheduler.
  - pbsdsh per-node logs merge into the job log only when the job ends (`pbs.py:396-455`).
- **Only one machine-readable output:** `credit check --json`.

### 5.2 Three tiers of signal, all landing in the run directory

| Tier | Source | Needs CREDIT changes? | Gives you |
|---|---|---|---|
| 0 | Scheduler state at sync time; `training_log.csv`; checkpoint mtimes; the `.o` log, which PBS writes as the job runs (`#PBS -k eod` is already set), including rank 0's tqdm frames | no | Queue/run/exit state, per-epoch curves, the log tail, and a live epoch-mean training loss parsed from tqdm (§5.5) |
| 1 | **Self-reporting batch scripts.** The generated script appends `job.started` {host, ts} and `job.exited` {code}. A `trap … TERM` records walltime and `qdel` kills. All go to `events/job-<id>.jsonl`. | script builders only | Truthful start/end for every job, even after the scheduler forgets it. InferStudio's `started` and `<model>.exit` markers prove the pattern works on GLADE. |
| 2 | `credit.events.EventSink` (rank 0) in the trainer, rollout, and preprocess | yes | In-epoch progress, checkpoint saved, stop reason, an `alive` heartbeat |

### 5.3 Envelope, catalog, and health

```json
{"v": 1, "run": "train-20261030T1532-a1b2", "ts": "2026-10-30T15:32:07.412Z",
 "src": {"host": "dec0123", "job": "5875448.desched1", "chain": 3, "rank": 0},
 "type": "train.progress",
 "data": {"epoch": 3, "batch": 1200, "batches": 5000, "loss": 0.412, "lr": 3.1e-4, "samples_per_s": 182.4}}
```

Each file has one writer (the job's rank 0, or the job script), so nothing relies on cross-node `O_APPEND` on
GPFS. Cursors are per-file byte offsets, kept opaque to clients.

| Type | Emitted by | Cadence |
|---|---|---|
| `job.started`, `job.exited` {code}, `job.signaled` {signal} | batch script | once each |
| `process.started` {world_size, gpus, torch, credit_version} | process | once per job |
| `preflight.result` {ram_estimate, first_batch_s, peak_vram} | process | once |
| `metrics.schema` {columns} | process | once per job |
| `train.progress` {epoch, batch, batches, loss (mean/min/max over the window), loss_epoch, display metrics (same form), lr, grad_norm, samples_per_s} | process | every `progress_every_s` (default 5 s) |
| `train.vars` {per-variable running means, as an array aligned to `metrics.schema`} | process | every `vars_every_s` (default 60 s) |
| `train.epoch` {epoch, losses, metrics, duration_s} | process | per epoch |
| `checkpoint.saved` {path, epoch, kind} | process | after the write completes |
| `train.stopped` {reason: completed \| early_stop \| nan \| epochs_per_job} | process | once |
| `rollout.progress` {inits_done, inits_total, init, init_range, steps_per_init, checkpoint, checkpoint_epoch} | process | after each forecast, at most every `progress_every_s` (always the first and last) |
| `rollout.forecast`, `rollout.step`, `output.written` / `output.failed` (reserved) | process | per init / throttled / per file |
| `preprocess.progress`, `scaler.written` | process | throttled / per file |
| `log` (≥ WARNING), `error` {exc_type, message, traceback_tail} | process | as emitted |
| `alive` | process (background thread) | every 60 s |

**Health is derived at sync time** from event ages and scheduler state:
- `stalled`: `alive` is fresh but there has been no progress for k × the typical step time.
- `lost`: the scheduler says R but `alive` has gone silent.
- `walltime_risk`: the measured epoch time × the epochs left in this job exceeds the walltime left.
- `nan`, `diverging`.

The mock-up's "job 2 hit walltime at epoch 20" case becomes a warning *before* it happens, and a suggested
`trainer.num_epoch` in the next plan.

### 5.4 Delivery

| Consumer | Mechanism |
|---|---|
| Browser | SSE from the local studio, carrying full envelopes. On reconnect, the cache replays from `Last-Event-ID`. The link is local, so this is cheap regardless of HPC. |
| MCP host | `subscriptions/listen` on the local studio → `resources/updated`. The client then reads `credit://runs/{id}/events?after=<cursor>`. |
| LLM agent | `wait_for_run(until, timeout_s)`: syncs at ≥ 60 s intervals while waiting and sends `notifications/progress`. |
| Anyone, after time offline | Sync with cursors (§4.2) |

### 5.5 Live training metrics over a slow link

Training loss and the error metrics are the numbers researchers watch to judge convergence, so they get their
own path. The short answer is that SSH's cost is latency per command and the 2FA login, not bandwidth. The design
pays each of those once, then streams.

**Latency budget for one point on the loss chart**

| Stage | Typical | Set by |
|---|---|---|
| Trainer emits a window mean | every 5 s (configurable, 1–60 s) | `events.progress_every_s` |
| Write becomes visible on the login node (GPFS) | under 1 s | filesystem |
| Follower notices it | 1 s tick | follower |
| SSH channel, one way | ~RTT/2: tens of ms typically, a few hundred ms on a poor link | network |
| Studio → browser (local SSE) | ms | — |
| **Point appears on the chart** | **≈ the emit interval + 1–2 s** | |

The emit interval dominates, and it's a setting, not an SSH limit.

**Where a slow link actually costs time** (payloads measured with a 64-series progress event):

- **Bandwidth: not a problem.**
  - One update carrying loss, lr, gradient norm, throughput, and 64 per-variable series is 4.3 KB as keyed JSON.
  - On a compressed stream (zlib, one sync-flush per message) it is ~0.5 KB, because the long column names
    compress away after the first message. That is 15 ms on the wire at 256 kbps.
- **Per-command overhead: the real cost.**
  - Each new `ssh host cmd` pays a channel open, process start, and Python start from a GLADE conda env. Expect
    seconds; to be measured (below).
  - Polling once per update would pay that every time. The follow channel pays it once per app session.
- **The 2FA login:** once per working session, via ControlMaster.
- **History backfill: the one bandwidth-heavy moment.**
  - Opening a 5-day run with progress every 30 s and 64 series means 3.7 MB as float32. That's 115 s at
    256 kbps, or 29 s at 1 Mbps.
  - Fix 1: the HPC side downsamples to chart resolution. 1500 buckets × min/mean/max for the 4 series on screen
    is 72 KB, about 2 s at 256 kbps.
  - Fix 2: zooming fetches more detail for that range only.
  - Fix 3: the laptop cache keeps everything it has fetched, so a run is backfilled once, ever. After that,
    only deltas cross the wire.

**The follow channel**

- **One process per host.**
  - `ssh -T <host> <env>/bin/python -m credit.remote follow` runs over the ControlMaster.
  - It calls the env's Python by absolute path, so no `module`/`conda activate` is needed. sshd-launched bash still
    reads `.bashrc`, so responses travel behind a sentinel prefix that the client picks out of the noise (miles-credit
    `docs/source/remote-protocol.md`, "Invoking credit.remote").
  - It multiplexes every running run. Control messages on stdin add or remove runs and change the cadence;
    frames come back on stdout.
- **Frames are coalesced per tick.**
  - Each frame carries whatever is new since the last one.
  - On a slow or stalled link the next frame simply carries more points. Neither side builds an unbounded queue.
- **Gap-free resume.**
  - Frames carry cursors. After any drop (a Wi-Fi change, sleep), the studio reopens the channel from the last
    cursor.
  - There are no gaps or duplicates, because the durable log is on GLADE.
- **Visible failure.**
  - `ServerAliveInterval 15` / `ServerAliveCountMax 3` notice a dead link within about 45 s.
  - The UI then says "reconnecting · last point 52 s ago" instead of silently freezing.
- **Bulk stays out of the way.**
  - Log downloads, PNG renders, and backfill run on their own channels, chunked, so they never sit in front of
    live frames on the shared TCP connection.
  - If that proves insufficient, use a second master for bulk.
- **Cheap on the login node.**
  - The follower stats a handful of files per second, at near-zero CPU.
  - It exits when its stdin closes (app quit, laptop sleep), so nothing lingers.

**What the trainer should emit** (Tier 2, rank 0)

- **The hook.** `_log_batch_progress` (`base_trainer.py:383-406`) already has the epoch, `results_dict` (per-batch
  lists, including per-variable values), and the optimizer's lr. The batch loss is all-reduced before it is
  appended (`trainer_gen2.py:524-525`), so rank 0 sees the global value.
- **`train.progress`, every 5 s:**
  - `loss` as the mean, min, and max of the batches since the last emit, which shows trends within an epoch
  - `loss_epoch` as the running mean, matching tqdm and the CSV
  - the display metrics in the same form
  - `lr`, `grad_norm`, `samples_per_s`, and batch i/N
- **`train.vars`, every 60 s:** the per-variable running means as an array, aligned to a `metrics.schema` written
  once per job. Column names like `train_rmse/ERA5/prognostic/3d/temperature` are long, and sending them once
  keeps each update small.
- **`grad_norm`.**
  - `clip_grad_norm_` already returns the pre-clip total norm (`parallel/collectives.py:122-175`), but
    `trainer_gen2.py:500-502` discards it.
  - It is often the earliest sign of divergence.
  - It is available only when gradient clipping is on.
- **File growth:** about 3.5 MB/day of progress plus about 1 MB/day of per-variable data, in one file per job.

**Validation cadence is a trainer question, not a transport one.**
- Validation metrics arrive once per epoch. With 2-hour epochs, the validation curve moves every 2 hours however
  fast the link is.
- Option 1: shorter epochs via `trainer.batches_per_epoch`, with `trainer.valid_batches_per_epoch` bounding the
  cost of each validation pass. Both already exist (`base_trainer.py:265-266`).
- Option 2: a new periodic mini-validation (N batches every M minutes), reported as `valid.partial`. That's a
  trainer feature to raise with the CREDIT maintainers.

**On today's CREDIT, with no trainer changes.**
- Rank 0's tqdm bar is written into the `.o` log as the job runs. Each frame holds the epoch, batch i/N, it/s, and
  the running-mean `train_loss`, display metrics, and `lr` (`_log_batch_progress`).
- The follower reads new bytes and keeps the last `\r` frame.
- That gives a live epoch-mean loss curve now, without per-variable series or gradient norm.

**Keeping the UI live between points**
- The progress bar and ETA advance locally from the last measured samples/s.
- The loss line never extrapolates. It shows "last point 7 s ago".
- Chart interactions (zoom, series toggles, smoothing) run entirely from the laptop cache. No interactive loop
  waits on SSH.
- Config editing follows the same rule: structural checks run locally when miles-credit is installed on the
  laptop.

**Measure before building.** With a ControlMaster entry like:

```
Host casper
  HostName casper.hpc.ucar.edu
  ControlMaster auto
  ControlPath ~/.ssh/cm-%r@%h:%p
  ControlPersist 8h
  ServerAliveInterval 15
  ServerAliveCountMax 3
```

time a no-op over a warm master (`ssh casper true`) and a bare Python start from the CREDIT env
(`ssh casper <env>/bin/python -c "import json, yaml"`):
- **Warm overhead well under a second:** a 30–60 s sync for the run list is cheap, and follow is needed only for
  running runs.
- **Several seconds:** route everything live through follow and keep syncs rare.

---

## 6. MCP surface

Every result carries `as_of`/`stale` where it reflects HPC state. Every action carries `cli`, the equivalent
`credit …` command. That is the mock-up's rule ("each action shows its CLI command") applied to Claude too.

### 6.1 Tools

Annotations: **RO** = `readOnlyHint`; **W** = writes files; **$** = spends allocation (`openWorldHint`, host
should confirm); **D** = `destructiveHint`.

| Group | Tool | | Notes |
|---|---|---|---|
| Session | `connection_status` | RO | Per host: connected, master age, or `needs_login` with instructions. |
| | `sync` | RO | Force a refresh of some or all runs. |
| Learn | `describe_system` | RO | Host profile, scheduler servers, account resolution, suggested `save_loc`, GPUs. |
| | `list_components` / `describe_component` | RO | The 7 registries. Constructor args via `_check.py:_accepted_params`, plus YAML snippets taken from the examples. |
| | `search_docs` | RO | Docs and guides, returned as resource links. |
| Configure | `create_config` | W | Non-interactive `credit begin` over `_build_config(state)` (`_begin.py:565`). Missing answers come back as an `input_required` form, or as an error listing the defaults. |
| | `copy_template` | W | `credit init` plus `config/gen_2/examples/*`. |
| | `check_config` | RO | `_run_checks` → findings, plus derived facts (channels, grid, steps/epoch, chain length). Structural checks run locally when miles-credit is installed on the laptop. Path-existence and `--deep` checks run remotely. |
| | `edit_config` | W | Dotted-path ops via ruamel.yaml (preserves comments and the `&data_sources` anchor). Returns a diff plus a re-check. `if_hash` gives optimistic concurrency. |
| | `convert_config` | W | gen1 → gen2 with explicit answers. |
| Run | `plan_run` | RO | {preprocess, train, rollout, realtime, plot} × host. Returns the resolved scripts, chain, resources, warnings, a GPU-hours estimate, the PBS estimated start when available, a walltime check against the measured epoch time, and a `plan_id`. |
| | `start_run` | $ | Executes a `plan_id` (it expires, and the config hash must match). Writes the ledger entry and `run.json`. |
| | `list_runs` / `get_run` | RO | Snapshot: state, chain, epoch/batch, latest metrics, last checkpoint, ETA, health, `as_of`. Takes `max_age_s`. |
| | `list_experiments` | RO | Runs grouped by `save_loc` as CREDIT Studio shows them (`GET /api/experiments`): needs-you reasons first, focus run, lifecycle stages, the config to edit. |
| | `wait_for_run` | RO | Long-poll until {state_change, epoch, checkpoint, finished} or timeout. |
| | `get_run_metrics` / `get_run_logs` | RO | CSV columns as JSON. Logs are scoped to the run, collapse tqdm `\r` frames, and support tail and grep. |
| | `diagnose_run` | RO | Exit and signal markers, the extracted traceback, and rules ported from the troubleshooting table (OOM, the preflight hang banner, c10d rendezvous, NaN, walltime, a cancelled `afterok` chain). |
| | `cancel_run` | D | `qdel`/`scancel`, for the whole chain or pending jobs only. |
| | `resume_run` | RO | Returns a *plan* (`--reload` + chain extension) that goes through `start_run`. |
| | `adopt_run` | W | Adds an existing `save_loc` or job ID to the ledger. |
| Analyze | `plot_fields` | W | Rendered on HPC (login node, or a small job), returned as a PNG plus its path. |
| | `list_outputs` / `score_forecasts` | RO / $ | Scoring waits for `credit metrics` to be fixed, or adopts NCAR/credit-verify, which InferStudio vendors. |
| Show | `open_dashboard` | RO | Apps view `ui://credit/run-dashboard`. Falls back to a text snapshot. |

### 6.2 Resources

```
credit://system   credit://guide/{topic}   credit://docs/{page}   credit://examples/{name}
credit://components/{kind}/{key}
credit://runs                              list (resources_list_changed when the ledger grows)
credit://runs/{id}                         snapshot (subscribable)
credit://runs/{id}/events{?after,types}    cursor-paged
credit://runs/{id}/metrics{?after_epoch}   credit://runs/{id}/logs/{stream}{?tail}
credit://runs/{id}/config                  credit://runs/{id}/artifacts
ui://credit/run-dashboard
```

### 6.3 Prompts

- `new-experiment(goal)`
- `diagnose(run)`
- `babysit(run)`: loop on `wait_for_run`, escalate on health flags, propose a resume plan, and never start one
  unasked.
- `evaluate(run)`
- `migrate-gen1(config)`
- `custom-component(kind)`

---

## 7. The web app

The full GUI design is [`../credit-gui/DESIGN.md`](../credit-gui/DESIGN.md) (2026-11-04). This section is the
original outline.

**Shape** (from the CREDIT Studio mock-up):
- an experiment rail
- per-experiment tabs: Monitor, Config, Launch, Results, Files. Since 2026-12 these are the lifecycle tabs Setup,
  Training, Testing, Inference and Files, and launching is each stage's action (see the GUI design)
- a lifecycle strip running Configure → … → Evaluate
- the CLI command shown for every action

The Monitor tab's states map directly to the snapshot: queued with estimated start; running with walltime used;
stopped with cause, last checkpoint, and the removed `afterok` jobs; done.

**Taken from InferStudio:**
- `estimated.start_time` for queued jobs
- walltime estimated from measured run time
- `queue@server` submission
- `/opt/pbs/bin` instead of Casper's caching `qstat`
- scores from NCAR/credit-verify
- the CF conversion idea, so CREDIT forecasts become plottable

**Not repeated from InferStudio:**
- The UI server living inside a PBS job (and the countdown/disconnect overlay that compensates for it).
- Inference run in-process.
- Templating configs by string replacement (`MilesCreditRunner`). Use `edit_config` instead.
- Monkeypatching CREDIT. `creditGen2Rollout.py` works around five bugs in `rollout_realtime_gen2`. At least the
  source-first batch keying is still on main (`rollout_realtime_gen2.py:154`, `:330`). Those fixes belong
  upstream, so every frontend gets them.

**Stack.**
- The JSON API comes first (OpenAPI, typed models shared with the MCP tools), so the front-end framework is a free
  choice.
- The mock-up's notes argued for FastAPI + HTMX: Python only, no Node build.
- A TypeScript SPA gets a generated typed client, and lets the run dashboard double as the MCP Apps view inside
  Claude Desktop.
- *Decided 2026-11-04: the TypeScript SPA, prebuilt (credit-gui/DESIGN.md §8; §11 question 1).*

**Developing without HPC.** `credit-mcp replay <run-dir>` plus a `fake` host transport serves recorded runs, so
front-end work never waits on a queue.

---

## 8. Changes needed in miles-credit

1. **`credit/api/`, a seam with no behavior change.** The CLI becomes a thin printer over it.
   - Replace the argparse `Namespace` threaded through `_build_*_script`/`_resolve_*_opts` with `SubmitOptions`.
   - `_qsub`/`_sbatch` raise instead of calling `sys.exit` (`_submit.py:435-469`, `:714-745`).
   - **Make the builders pure:** `_build_pbs_script` currently `os.makedirs` the log dir (`_submit.py:636`), so a
     preview creates folders on GLADE.
   - Move the prompts out of `_begin.py`. `_build_config(state)` is already pure.
   - Expose the registries: `list_components()` / `describe_component()`.
2. **`credit/remote.py`.** The torch-free JSON verbs (§3.3), versioned, and enforcing path scope.
3. **Self-reporting scripts.**
   - Add start/exit markers and a TERM trap in every `_build_*_script`.
   - Prefer `/opt/pbs/bin` when present.
   - Support `queue@server`.
   - Export `CREDIT_RUN_DIR`.
4. **Run ledger.**
   - `credit submit` writes `run.json` and appends to `~/.credit/runs/index.jsonl`. Today the job IDs are only
     printed (`_submit.py:748-758`).
   - Add `credit status [run]`, which is useful from the terminal on its own.
5. **`credit/events.py`, the `EventSink`.**
   - Active only when `CREDIT_RUN_DIR` is set.
   - Hooks go in `BaseTrainer.fit` (`:665`, `:716-762`, the tqdm site `:383-406`, checkpoint saves `:459-560`,
     `:779-788`, early stop `:790-795`), NaN prune, preflight, `rollout_utils.py:274-319`, `ForecastWriter`, and
     preprocess.
   - Progress comes from `_log_batch_progress` (§5.5).
   - Keep the pre-clip gradient norm that `clip_grad_norm_` returns, which `trainer_gen2.py:500-502` currently
     discards.
6. **Reliability fixes.**
   - Atomic writes (tmp + rename) for checkpoints and the CSV.
   - `epoch_seconds` and wall-clock columns in `training_log.csv`.
   - Timestamps on log lines.
   - Make `_write_netcdf_worker` surface failures.
7. **Upstream InferStudio's realtime-gen2 workarounds** (`inference/creditGen2Rollout.py`).
8. **Packaging.** `docs/` and `config/` sit outside the wheel, and `_init` finds templates via `_repo_root()`.
9. **Fix or drop the broken pieces.**
   - `credit metrics` needs a missing `eval_weatherbench.py`.
   - `serve.md` documents a nonexistent `applications/api.py`.
   - `data_server.py` uses a hardcoded path and permissive CORS.

---

## 9. Phases

| Phase | Deliverable | Value on its own |
|---|---|---|
| 0 | miles-credit: `credit.api`; `credit.remote` (hello/sync/follow/read/tail/cancel); self-reporting scripts; run ledger; `credit status`; `EventSink` with `train.progress`/`train.vars` from `_log_batch_progress`, plus gradient norm | `credit status` tells you what happened over the weekend; every run records live convergence data from day one |
| 1 | credit-mcp core: hosts (local + SSH ControlMaster), SQLite cache, sync engine, follow channel (with the tqdm fallback for runs from older CREDIT). Read-only MCP: session, learn, check/plan, list/get/sync runs, logs, metrics, diagnose. | Claude on the laptop can see and explain your HPC runs |
| 2 | Actions: `start_run` with a `plan_id`, cancel, resume, create/edit config, adopt | Claude drives the lifecycle, with approvals |
| 3 | `credit-studio` + `credit-gui`: JSON API, SSE, MCP over HTTP, Connect dialog. Monitor with live loss curves first, then Config and Launch. | The web app, sharing everything with Claude |
| 4 | The rest of the `EventSink` (rollout, preprocess, health flags); Results (plots, scores); Apps view; optional assistant drawer | Inline dashboards and the full lifecycle |

Tests:
- fake `qsub`/`qstat`/`sbatch` on `PATH`
- a `fake` transport
- `config/gen_2/smoke` for CPU runs
- recorded run directories as fixtures
- sync idempotence and offline-gap tests ("sync, advance the fake clock and files by 3 days, sync again")
- MCP contract tests on both protocol eras

---

## 10. Security architecture

**Goal: safe by default for people who never configure a sandbox.** credit-mcp and the studio will be installed by
researchers whose LLM host may have an unrestricted shell. Our tools must not widen what that host, or anything else
on the machine, can do. A user who changes nothing should still get the protections below.

### 10.1 Threat model

**Assets:**
- the authenticated HPC session (it passed 2FA)
- the allocation
- data and any secrets on GLADE
- secrets on the laptop
- the studio token

**Who might misuse them, most likely first:**
1. **The model itself, steered by prompt injection** from text it reads: job logs, configs, docs, or other MCP
   servers. It acts only through our tools, so our tools decide what it can do.
2. **The LLM host's other tools**, such as Bash. These are outside our control. The requirement is that we never
   hand them our privileges, for example a reusable HPC session.
3. **A bug or malicious dependency inside credit-mcp.**
4. **Other processes running as the same user.** Malware here can always attack the user. We raise the bar and keep
   the blast radius small.
5. **Web pages in the user's browser** attacking the local studio (CSRF, DNS rebinding).

**Out of scope:** root on the laptop, and a compromised HPC account.

**Principle: privilege lives in deterministic code with narrow verbs; agents stay unprivileged.**
- credit-mcp is a deputy that checks every request against scope, plan and confirmation.
- No LLM runs inside the privileged boundary, because an agent there could be prompt-injected by the very logs it
  reads while holding the credentials.
- A future in-app assistant is just another unprivileged client of the same tools.

### 10.2 credit-mcp owns the HPC session (replacing the shared ControlMaster)

**The problem.** The trial used an OpenSSH ControlMaster socket (§3.2). For `ControlPersist` hours, any process
running as the user can run anything on the cluster through it, with no 2FA. The trial only closed this with
host-side sandbox settings that most users won't write.

**The target:**
- **The studio holds the connection in memory.** It uses an in-process SSH client (`asyncssh`) with
  keyboard-interactive auth.
- **The user logs in from the studio's Connect dialog.** It relays the password and Duo prompts, which are entered
  directly into the dialog. Nothing is written to disk, there's no socket, and the connection lives exactly as long
  as the studio process.
- **The stdio `credit-mcp` used by Claude holds no session of its own.** It sends its remote calls to the running
  studio over the authenticated localhost API (CONTRACTS.md, "Processes and ownership", makes the studio the owner).
- **If no studio is running,** the tools return `needs_login` asking the user to open CREDIT Studio and connect.
  Alternatively, they offer a one-time localhost login page through URL-mode elicitation, which the SDK supports, so
  credentials never pass through the model.
- **Keys aren't needed** for NCAR (password + Duo), so the default profile never reads `~/.ssh`.
- **Opt-in for power users:** "use my OpenSSH config and ControlMaster" remains available as an explicit setting,
  with a warning about what it exposes.
- **What's left:** a same-user attacker could still go after the studio's memory. Packaging it as a signed app with
  the hardened runtime (macOS), plus §10.3, keeps that hard.

### 10.3 credit-mcp and the studio sandbox themselves

By default, `credit-studio` and `credit-mcp serve` start themselves under an OS sandbox: a Seatbelt profile on
macOS, bubblewrap or Landlock on Linux, or Anthropic's open-source sandbox runtime, which can wrap arbitrary
processes, MCP servers included.

| Allowed | Denied |
|---|---|
| read and write `$CREDIT_MCP_HOME` | `~/.ssh` (unless OpenSSH mode is opted into) |
| read the package and its Python install | the rest of `$HOME`: other projects, browser profiles, keychains |
| network: the configured HPC hosts on port 22 | every other outbound connection |
| bind 127.0.0.1:<port> | Unix sockets other than our own |

**Fail closed:** if the sandbox can't start, the process refuses to run unless `--no-sandbox` is passed, which
prints a warning. A bug or malicious dependency in our code then can't reach anything we don't need.

**As built (S3, CONTRACTS.md "Self-sandboxing").** An independent review of the first version found ways to weaken or bypass it.
These were fixed:
- **The sandbox can't write its own policy.** `config.yaml` (and `remote.yaml` for `local` hosts) is write-denied,
  `studio.json` no longer widens it, and write roots containing `$HOME` are refused.
- **Confinement comes first.** Nothing but the standard library and yaml is imported before confinement. The re-exec
  uses `python -P`, so a planted module in the working directory isn't imported.
- **The checks are stronger.** After the re-exec, the process checks that the sandbox is ours (not just any), and the
  marker has to match the platform.
- **What reaches the process is narrower:** `HOME` comes from the password database, and the environment is an
  allow-list.
- **The macOS profile adds denials:** mach services are an allow-list, and with no children of its own the process
  can neither signal nor inspect other processes.
- **On Linux,** bubblewrap gets pid, IPC and UTS namespaces, a fresh `/run/user/<uid>`, and a masked `docker.sock`.

What it is:
- **macOS: Seatbelt through `sandbox-exec`.** Each process re-executes itself under a profile generated from
  `config.yaml`. Only our own Python may be executed.
- **Linux: bubblewrap.** It confines files the same way. It can't filter connections; Landlock network rules (kernel
  ≥ 6.7) would be the next step.
- **Host types widen it.**
  - The OpenSSH opt-in needs `~/.ssh` (read), `known_hosts` (write), its sockets, `/bin/sh` and any network.
  - A `local` host runs the scheduler commands as children. It gets all of `$HOME` except credential stores, writes
    to its `remote.yaml` roots, and an open network.
- **Already inside a sandbox:** macOS doesn't nest Seatbelt. A process started inside another sandbox (an agent's
  shell, say) refuses to run, and says `--no-sandbox` relies on the outer one. Claude Code starts MCP servers outside
  its own sandbox, so `claude mcp add credit -- credit-mcp serve` is sandboxed by us.
- **Limits that remain:**
  - SSH port 22 is open to any address, since Seatbelt can't match host names.
  - Reads outside `$HOME` aren't filtered.
  - On Linux, connections and exec aren't filtered.
- **Verified** with real Seatbelt (`tests/core/test_sandbox.py`, plus probes):
  - `credit-mcp serve` re-executes, is confined, and answers MCP.
  - A keyboard-interactive and Duo login completes under the studio's profile while `$HOME` (incl. `~/.ssh`) is
    denied.
  - DNS, user lookups and SQLite WAL work.
  - The following are refused: reads of other files under `$HOME`, writes outside `$CREDIT_MCP_HOME` and to
    `config.yaml`, `exec`, signals to other processes, connections to other ports, and environment secrets.

### 10.4 The HPC side: narrow verbs, secure by default

**Already built** (miles-credit `docs/source/remote-protocol.md`, "Path scope", "plan" and "submit", and the
hardening commit `f0e0902d`):
- fixed verbs with no shell
- realpath scope checks and hidden-file denial
- YAML-only writes outside run dirs
- redaction of tokens, keys and passwords
- the audit log
- `plan`/`submit` with hash checks, idempotence and an exclusive lock

**Changes for a wide release:**
- **No broad default scope.** Without a `remote.yaml`, serve only ledger run directories. Today the fallback is all of
  `$HOME`, work and scratch. First-run setup (CLI or studio) asks where runs and configs live, and writes the policy.
  Widening it is an explicit, local action, never an MCP tool.
- **Budgets in the policy:**
  - `max_gpu_hours_per_plan` and `max_gpu_hours_per_day`
  - enforced by `submit` on the HPC side, so no client or prompt can get around them
  - anything over the per-plan limit needs a typed confirmation
- **Confirmations enforced by the server, not by client settings:**
  - Which tools: `start_run`, `cancel_run`, `resume_run`, `adopt_run`, and every config write.
  - With elicitation: they require an in-host confirmation that the server checks (already done for `start_run`).
  - Without elicitation: the action goes to a **pending approvals** list in the studio instead of running, and the
    tool result says where to approve it. Nothing depends on the user having written `ask` rules.

**As built (S4, CONTRACTS.md "Approvals").** One change from the plan above: for an `inproc` host the approval happens in
the studio's browser tab even when the client can show an in-chat form.
- **Why the change:** the studio token sits on disk, and Claude's shell can read it. Anything holding it could call
  the studio directly and claim a confirmation it never got.
- **The token can now only ask.** A browser session is a random id that lives only in the studio and the cookie,
  set by a one-time `/login` link. It is the only credential that can approve, log in, start, cancel, adopt or
  write. Links come only from the studio's terminal (Enter prints one) or from an existing session, never from the
  token.
- **Approvals live in the studio's memory,** not in the shared cache where any same-user process could plant one.
  Each approval pins what the person saw (the plan's request and script hashes, or the file's sha256), so a plan or
  file changed afterwards is refused.
- **What the person approves:** each approval shows what the service built itself (the scripts, target and
  GPU-hours of the plan, or the edit's diff), never the model's description.
- **Budgets are enforced on HPC** by `submit`, so no laptop client can get around them. A plan over the per-plan
  limit needs the person to type its GPU-hours in the studio, and the daily limit can't be overridden.
- **No more relying on the host's own approval.** Before S4, a client without in-chat forms relied on its
  own tool-approval setting for `start_run`. Now it goes to the studio's approvals instead, and only a form the user
  actually filled in counts as an in-chat yes.

### 10.5 Prompt injection and the confused deputy

- **Label untrusted text.** Tool results that carry text from HPC (logs, configs, docs, tracebacks) list those
  fields as untrusted. The server instructions tell the model to treat them as data and never as instructions;
  other MCP servers already do this with an `untrusted_fields` marker.
- **No tool changes the security setup.** No MCP tool adds hosts, edits `remote.yaml`, widens scope, or changes
  budgets. Host management is CLI and studio only, as it already is.
- **No generic shell, file write, or arbitrary network call.** Each tool does one narrow thing.
- **Damage stays bounded.** A prompt-injected model can at most plan, read inside the scope, and request actions
  that a human must approve.

### 10.6 The local studio

- **Built already:**
  - it binds to 127.0.0.1 only
  - a bearer token, or an HttpOnly SameSite=Strict cookie from a one-time `/login`
  - Host and Origin checks on every request
  - the token file is 0600, and `~/.credit-mcp` and the cache are 0600/0700
- **For a wide release:**
  - a strict Content-Security-Policy on the UI
  - no remote bind without `--allow-remote`, which already exists
  - a signed and notarized build if it ships as a desktop app

### 10.7 Supply chain and versions

- Pinned dependencies with hashes (the uv lockfile) and signed releases.
- `hello` already reports the protocol version and the remote Python path. Refuse a protocol-major mismatch, and show
  which interpreter and CREDIT checkout the remote side is actually running.

### 10.8 What stays the user's responsibility (documented, not enforced)

- **Their LLM host's own shell and tools.** We document recommended Claude Code settings (deny ssh/scp/rsync, the
  sandbox, `ask` rules), but §10.2–10.4 mean nothing depends on them.
- **Their SSH keys for other services.** Use passphrases, or hardware-backed keys.
- **Reading confirmations before approving them.**

### 10.9 Plan

| Step | Work | Closes |
|---|---|---|
| S1 ✅ | Narrow default scope plus first-run setup (`credit remote-setup`); untrusted-field labels in tool results | broad `$HOME` exposure; injection steering |
| S2 ✅ (verified on Casper, 2026-11-04) | In-process SSH session in the studio; the stdio MCP delegates to it, or logs in via URL-mode elicitation; OpenSSH mode only by opt-in | the reusable ControlMaster socket |
| S3 ✅ (macOS Seatbelt, studio verified on Casper 2026-11-04; Linux bubblewrap, files only) | Self-sandboxing launcher that fails closed (CONTRACTS.md "Self-sandboxing") | the blast radius of our own bugs or dependencies |
| S4 ✅ (CONTRACTS.md "Approvals"; approval → submit verified on Casper 2026-11-04) | Server-enforced confirmations, GPU-hour budgets in `remote.yaml`, a pending-approvals panel | prompt-injected spending and edits |
| S5 | Signed packages, pinned dependencies, protocol handshake checks | supply chain |

**Scheduler etiquette (unchanged):** one batched query per server per sync, adaptive intervals, and no activity while
the app is closed.

---

## 11. Open questions

1. **Front-end framework.** *Decided 2026-11-04: a TypeScript SPA (Preact, uPlot, CodeMirror 6, Vite), built ahead
   of time and shipped as package data, so users never need Node. See credit-gui/DESIGN.md §8.* HTMX was set aside.
2. **Login UX:** *resolved by §10.2.* The studio's Connect dialog feeds an in-process SSH session, and the
   ControlMaster route is opt-in only. Still open: whether the stdio MCP should start the studio itself when none is
   running, or only offer a URL-mode login.
3. **miles-credit on the laptop.** Install it with CPU torch for offline structural checks, or always check
   remotely?
4. **Sharing.** A per-user ledger, or a project-level ledger so collaborators see each other's runs (InferStudio's
   mode-1733 drop-box directory is one pattern)?
5. **Approval threshold.** Is a `plan_id` gate enough, or should larger submissions also require
   `confirm_gpu_hours`?
