# credit-mcp — interface contracts (v1)

This file is the source of truth for the interfaces between the three parts:

- **HPC side** (`cmd/miles-credit`, branch `cmd/mcp-support`): `credit/runs.py`, `credit/events.py`,
  `credit/remote.py`, and the batch-script and ledger changes in `credit/cli/`.
- **Core** (`cmd/credit-mcp/src/credit_mcp/core/`): transports, cache, sync, follow, health, planner,
  `Service`.
- **Faces** (`cmd/credit-mcp/src/credit_mcp/faces/`): MCP server, JSON API, SSE, `credit-studio` and
  `credit-mcp` entry points.

Typed versions of the laptop-side shapes are in `src/credit_mcp/models.py`. The `Service` interface is in
`src/credit_mcp/service_api.py`. Those two files and this one are owned by the orchestrator: if you need a change,
say so in your report instead of editing them. See `DESIGN.md` for the reasoning behind everything here.

Conventions:
- Timestamps are ISO-8601 UTC with a `Z` suffix and millisecond precision: `2026-10-30T15:32:07.412Z`.
- All JSON is UTF-8.
- Paths on the HPC side are absolute after `os.path.expandvars` and `expanduser`.

---

## 1. On-disk layout (HPC side)

```
$CREDIT_HOME/                        default ~/.credit (override with the env var; tests always override)
  runs/index.jsonl                   the ledger (§2)
<save_loc>/.credit/runs/<run_id>/    the run directory
  run.json                           §3; written only by submit, cancel and adopt, never by jobs
  config.yml                         snapshot of the config at submit time
  scripts/job-<index>.sh             the exact scripts that were submitted
  events/
    submit.jsonl                     writer "submit": run.created, job.submitted, run.cancelled
    <job_key>.script.jsonl           writer "script": job.started, job.exited, job.signaled
    <job_key>.proc.jsonl             writer "proc": everything CREDIT itself emits (rank 0 only)
```

- **`run_id`**: `<kind>-<YYYYmmddTHHMMSS>-<4 lowercase hex>`, for example `train-20261030T153207-a1b2`. The
  timestamp is UTC.
- **`job_key`**:
  - the numeric part of the scheduler job id (`5875448` from `5875448.desched1`)
  - `local-<pid>` for the local scheduler
- **One writer per file.** No file ever has two concurrent writers.
- **Line format.** Every line is one complete JSON object followed by `\n`. A reader must ignore a trailing
  partial line and must not advance its cursor past one.

Environment the batch script exports before CREDIT starts:
- `CREDIT_RUN_DIR`: the run directory
- `CREDIT_JOB_KEY`
- `CREDIT_RUN_ID`

`credit.events` is a no-op unless `CREDIT_RUN_DIR` is set.

## 2. Ledger: `$CREDIT_HOME/runs/index.jsonl`

The ledger is append-only, one object per line:

```json
{"v": 1, "run_id": "train-20261030T153207-a1b2", "run_dir": "/abs/.credit/runs/train-…", "kind": "train",
 "name": "wxformer_1deg_v3", "config": "/abs/config.yml", "save_loc": "/abs/save_loc",
 "created": "2026-10-30T15:32:07.412Z", "created_by": "cli"}
```

- To remove a run from view, append `{"v": 1, "run_id": "…", "removed": true}`. Nothing is ever rewritten.
- The ledger offset used in sync is a byte offset.
- Writers append with a single `write()` of the encoded line, with the file opened in `O_APPEND` mode.

## 3. `run.json`

```json
{
  "v": 1,
  "run_id": "train-20261030T153207-a1b2",
  "name": "wxformer_1deg_v3",
  "kind": "train",
  "created": "2026-10-30T15:32:07.412Z",
  "created_by": "cli",
  "config": "/abs/original/config.yml",
  "config_snapshot": "config.yml",
  "config_sha256": "…",
  "save_loc": "/abs/save_loc",
  "target": {"scheduler": "pbs", "cluster": "derecho", "server": "desched1", "queue": "main",
             "account": "NAML0001", "nodes": 2, "gpus": 4, "cpus": 64, "mem": "480GB",
             "walltime": "12:00:00", "log_dir": "/abs/save_loc/logs"},
  "epochs_total": 100,
  "epochs_per_job": 10,
  "jobs": [
    {"index": 1, "job_id": "5875448.desched1", "job_key": "5875448", "depends_on": null,
     "config": "/abs/original/config.yml", "script": "scripts/job-1.sh",
     "submitted": "2026-10-30T15:32:08.001Z"}
  ],
  "cancelled": null
}
```

- **`kind`**: one of `preprocess | train | rollout | realtime`.
- **`created_by`**: one of `cli | mcp | gui`.
- **`target.scheduler`**: one of `pbs | slurm | local`.
- **`epochs_total` / `epochs_per_job`**: train runs only, otherwise `null`. They come from `trainer.epochs` and
  `trainer.num_epoch`.
- **`cancelled`**: `null`, or `{"at": ts, "scope": "all" | "pending", "job_ids": [...]}`.
- **Writes are atomic:** write a temporary file, then rename it into place.

## 4. Events

### 4.1 Envelope

Every line in `events/*.jsonl` has this shape:

```json
{"v": 1, "ts": "2026-10-30T15:32:07.412Z", "type": "train.progress",
 "src": {"writer": "proc", "job": "5875448", "host": "dec0123", "rank": 0},
 "data": {}}
```

Readers must tolerate unknown `type`s and unknown keys.

### 4.2 Types (v1)

| type | writer | data |
|---|---|---|
| `run.created` | submit | `{kind, created_by}` |
| `job.submitted` | submit | `{index, job_id, job_key, depends_on}` |
| `run.cancelled` | submit | `{scope, job_ids}` |
| `job.started` | script | `{host}` |
| `job.exited` | script | `{code}` (shell exit status of the CREDIT command) |
| `job.signaled` | script | `{signal}` (`"TERM"`, written by a `trap` before the script exits) |
| `process.started` | proc | `{pid, world_size, credit_version, torch_version, gpus}` |
| `metrics.schema` | proc | `{columns: [str]}`: per-variable train column names, e.g. `train_rmse/ERA5/prognostic/3d/temperature` |
| `train.progress` | proc | see §4.3 |
| `train.vars` | proc | `{epoch, batch, values: [number \| null]}`, aligned to the most recent `metrics.schema` |
| `train.epoch` | proc | `{epoch, row: {column: value}}`: the `training_log.csv` row for that epoch |
| `checkpoint.saved` | proc | `{path, epoch, kind}`, where kind is `latest \| ema \| best \| best_ema \| backup \| epoch` |
| `train.stopped` | proc | `{reason, epoch}`, where reason is `completed \| early_stop \| nan \| epochs_per_job` |
| `rollout.forecast` | proc | `{init_time, steps}` |
| `rollout.step` | proc | `{init_time, step, fhr}` (throttled) |
| `output.written` / `output.failed` | proc | `{path}` / `{path, error}` |
| `preprocess.progress` | proc | `{batch, batches}` (throttled) |
| `log` | proc | `{level, logger, message}`, WARNING and above |
| `error` | proc | `{exc_type, message, traceback_tail}`, written once before the process exits on an exception |
| `alive` | proc | `{}`, from a daemon thread every `alive_every_s` (default 60) |

### 4.3 `train.progress`

```json
{"epoch": 3, "batch": 1200, "batches": 5000,
 "loss": {"mean": 0.412, "min": 0.398, "max": 0.431, "n": 24},
 "loss_epoch": 0.455,
 "metrics": {"acc": {"mean": 0.91, "epoch": 0.90}},
 "lr": 0.00031, "grad_norm": 1.83, "samples_per_s": 182.4}
```

- **`loss`**: statistics over the batches since the previous `train.progress`.
- **`loss_epoch`**: the running mean for the epoch, the same number tqdm shows.
- **`metrics`**: `display_metrics` (from `train_<name>`), in the same window/epoch form.
- **`grad_norm`**: `null` when gradient clipping is off.
- **`samples_per_s`**: may be `null`.
- **Cadence.** Emit at most every `progress_every_s` (default 5). Also emit on the last batch of an epoch.
  `train.vars` follows the same rule with `vars_every_s` (default 60).
- **Config.** Cadences come from env vars `CREDIT_EVENTS_PROGRESS_EVERY_S`, `CREDIT_EVENTS_VARS_EVERY_S` and
  `CREDIT_EVENTS_ALIVE_EVERY_S`. These are overridden by a config block
  `events: {progress_every_s, vars_every_s, alive_every_s}` when present.

## 5. `credit.remote`: the HPC-side protocol

### 5.1 Invocation

```
<python> -m credit.remote <verb>
```

- **Requests.** The request is one JSON object on stdin; empty stdin means `{}`.
- **Responses.** Every verb except `follow` writes exactly one JSON object to stdout:
  - success: `{"ok": true, "protocol": 1, "result": {...}}`
  - failure: `{"ok": false, "protocol": 1, "error": {"code": "...", "message": "...", "fix": null}}`
- **Exit codes.** The exit code is 0 whenever a response object was written, even for application errors.
  Non-zero means the module itself crashed.
- **Error codes:**
  - `bad_request`
  - `not_found`
  - `forbidden_path`
  - `scheduler_error`
  - `config_error`
  - `conflict` (hash mismatch)
  - `unsupported`
  - `needs_dependency` (a heavy verb couldn't import torch or other dependencies)
  - `internal`

**Import budget.** These verbs import only the stdlib, `yaml`, and `credit.runs`/`credit.remote`, never torch,
numpy or xarray:
- `hello`
- `sync`
- `follow`
- `read`
- `ls`
- `logs`
- `cancel`
- `write`
- `history`
- `adopt`
- `submit`
- `plan`

`credit.cli` currently imports without torch; keep it that way. The heavy verbs are `check`, `components`,
`build_config`, `docs` and `render`. They import lazily inside the verb.

**Environment:**
- `CREDIT_HOME`: the ledger root.
- `CREDIT_PBS_BIN`: the directory holding `qsub`/`qstat`/`qdel`. Default `/opt/pbs/bin` if it exists, otherwise
  `PATH`. Casper's `qstat` on `PATH` is a caching wrapper.
- `CREDIT_SLURM_BIN`: likewise for SLURM.
- `CREDIT_REMOTE_ALLOW`: extra allowed roots, colon-separated.

### 5.2 Path scope (the security boundary)

`read`, `ls`, `logs` and `write` accept only paths whose `realpath` lies under an allowed root. The allowed roots
are:
- `$HOME`
- `$SCRATCH`, `$WORK` and `$PSCRATCH` when set
- `/glade/work/$USER` and `/glade/derecho/scratch/$USER` when they exist
- every ledger run's `run_dir`, `save_loc`, and the directory containing its `config`
- each entry of `CREDIT_REMOTE_ALLOW`

`write` additionally accepts only `.yml`, `.yaml` and `.json` files. Anything else gets `forbidden_path`.

### 5.3 Cursors

A run cursor is a JSON object. The laptop stores it and sends it back unchanged; only `credit.remote` interprets
it.

```json
{"events": {"submit.jsonl": 812, "5875448.proc.jsonl": 18234},
 "csv": {"rows": 34, "size": 20811, "mtime": 1730301127.5},
 "logs": {"5875448": 120034}}
```

`null` means "from the beginning".

### 5.4 Verbs

**`hello`** `{}` → `{protocol, credit_version, python, host, user, system, schedulers: {pbs, slurm}, pbs_bin,
credit_home, allowed_roots}`
- `system` is one of `casper | derecho | perlmutter | ncar | local`. It comes from hostname rules equivalent to
  `_begin._detect_system`, but must not import torch.

**`sync`**
- Request:
  ```json
  {"ledger_offset": 0,
   "runs": {"<run_id>": <cursor|null>},
   "skip_progress_on_backfill": true,
   "log_tail_bytes": 65536,
   "scheduler": true}
  ```
- Response:
  ```json
  {"as_of": ts, "ledger_offset": int, "ledger": [ledger lines since the offset],
   "runs": {"<run_id>": RunDelta},
   "scheduler": {"<job_id>": JobState},
   "scheduler_errors": {"<server or scheduler>": "message"}}
  ```
- **Which runs are included:** every run named in `runs`, plus every run that appears in the returned ledger
  lines (cursor `null`).
- **`skip_progress_on_backfill`:** for runs whose cursor is `null`, omit `train.progress` and `train.vars` lines
  from the returned events, but still advance the cursor past them. The laptop then fetches charts with `history`.
- **`scheduler: true`:** query the state of every job of every included run that isn't in a final state. Make one
  `qstat -x -f -F json <ids…>` call per PBS server (`sacct --json -j <ids>` for SLURM). Local jobs get a pid
  check. A job the scheduler no longer knows has state `gone`.

`RunDelta`:

```json
{"run": <run.json object, present when the cursor was null or run.json's mtime changed, else null>,
 "events": [<event>, …],
 "csv": {"columns": [str], "rows": [[…]], "first_row": int, "reset": bool} | null,
 "logs": {"<job_key>": {"path": str, "text": str, "current_frame": str|null, "offset": int, "truncated": bool}},
 "cursor": <new cursor>,
 "missing": bool}
```

- **`events`:** every complete line from every `events/*.jsonl` past its cursor offset, sorted by `ts`. Each
  event gets an added `"file"` key holding the file name.
- **`csv`:** `<save_loc>/training_log.csv` when its size or mtime changed.
  - `rows` are the rows at index ≥ `cursor.csv.rows`.
  - If the file now has fewer rows than the cursor says, return all rows with `reset: true`.
  - Numbers are parsed as floats where possible; the rest stay strings.
- **`logs`:** per job, the bytes from the cursor offset to EOF, capped at `log_tail_bytes`.
  - If there are more bytes than that, skip ahead and set `truncated: true`.
  - **Collapse each `\n`-terminated line to the text after its last `\r`.** These are tqdm frames.
  - `offset` advances to just after the last `\n`.
  - `current_frame` is the segment after the last `\r` in the file's unterminated tail, if there is one. That's
    the live tqdm bar. Read it from at most the last 4096 bytes.
  - The log file is the scheduler output file found by glob in `target.log_dir`: `*.o<job_key>` for PBS,
    `*-<job_key>.out` for SLURM, `<job_key>.log` for local.
- **`missing`:** `true` when the run directory no longer exists.

`JobState`:

```json
{"state": "queued|held|running|finished|gone|unknown", "raw_state": "Q", "exit_status": 0|null,
 "exec_host": "dec0123"|null, "estimated_start": ts|null, "walltime_used": "07:12:03"|null,
 "walltime_limit": "12:00:00"|null, "comment": str|null}
```

**`follow`** (streaming)
- stdin carries newline-delimited control messages:
  - first: `{"runs": {"<run_id>": cursor}, "interval_s": 2, "log_tail_bytes": 16384}`
  - later: `{"add": {"<run_id>": cursor}}`, `{"remove": ["<run_id>"]}`, `{"interval_s": n}`
- stdout carries newline-delimited frames, flushed after each one:
  - `{"type": "hello", "protocol": 1, "ts": …}` first
  - `{"type": "frame", "ts": …, "runs": {"<run_id>": RunDelta}}`, only when something changed. These never
    include `run` unless `run.json` changed, and never include scheduler state.
  - `{"type": "ping", "ts": …}` after 15 s without a frame
  - `{"type": "error", "error": {...}}` for per-run problems; the stream continues.
- Each tick it `stat`s only the files it needs.
- It exits cleanly when stdin reaches EOF.

**`read`** `{"path": abs, "offset": 0, "length": 1048576, "encoding": "auto"}` → `{path, size, mtime, sha256,
offset, data, encoding: "utf-8"|"base64", eof}`
- With `encoding: "auto"`, text files come back as `utf-8` (with `errors=replace`) and binary files as `base64`.
- `sha256` covers the whole file, and only for files of 16 MB or less.

**`ls`** `{"path": abs, "pattern": "*", "limit": 1000}` → `{path, entries: [{name, type: "file"|"dir", size,
mtime}], truncated}`

**`logs`** `{"run_id", "job_key": null, "tail_bytes": 65536, "grep": null}` → `{job_key, path, text,
current_frame}`
- `job_key: null` means the latest job that has a log file.
- `text` gets the same `\r` collapsing as sync.
- `grep` is a Python regex, applied line by line after collapsing.

**`write`** `{"path": abs, "text": str, "if_sha256": str|null}` → `{path, sha256}`
- `if_sha256: null` means the file must not exist.
- A mismatch returns `conflict`.
- The write is atomic.

**`history`** `{"run_id", "fields": ["loss.mean", "loss_epoch", "lr", "grad_norm"], "buckets": 1500,
"t0": ts|null, "t1": ts|null}` → `{"t": [ts], "fields": {"<field>": {"min": [], "mean": [], "max": []}},
"points": int}`
- It downsamples `train.progress` events into time buckets.
- Fields are dotted paths into `data`; `metrics.<name>.mean` also works.
- `train.vars` columns can be requested as `vars.<column>`.

**`cancel`** `{"run_id", "scope": "all"|"pending"}` → `{cancelled: [job_id], errors: {job_id: message}}`
- `pending` means jobs not yet running.
- It uses `qdel`, `scancel`, or kill on the local process group.
- It appends `run.cancelled` and updates `run.json`.

**`plan`**
- Request:
  ```json
  {"kind": "train", "config": "/abs/config.yml", "scheduler": "pbs", "cluster": "derecho",
   "options": {"gpus": 4, "nodes": 2, "cpus": null, "mem": null, "walltime": null, "account": null,
               "queue": null, "gpu_type": null, "chain": null, "reload": false, "jobs": 1,
               "init_time": null, "steps": 40, "conda_env": null, "launcher": "mpiexec", "created_by": "mcp"}}
  ```
- Response: `{"plan": Plan}`, where `Plan` is:
  ```json
  {"run_id": "train-…", "run_dir": "/abs/save_loc/.credit/runs/train-…", "kind": "train",
   "config": "/abs/config.yml", "config_sha256": "…", "save_loc": "/abs/save_loc", "name": "…",
   "target": {…as in run.json…}, "epochs_total": 100, "epochs_per_job": 10,
   "jobs": [{"index": 1, "script": "<full script text>", "config": "/abs/config.yml or reload config",
             "depends_on_index": null}],
   "warnings": ["…"], "gpu_hours_estimate": 960.0,
   "cli": "credit submit --cluster derecho -c /abs/config.yml --gpus 4 --nodes 2 --chain 10"}
  ```
- **Purity.** `plan` is pure: it creates no files and no directories.
- **Scripts.** They are final: they include the markers, the `CREDIT_*` exports, and `-o <log_dir>`. Chain
  dependencies are not written into the scripts. `submit` passes them on the command line instead
  (`qsub -W depend=afterok:<id>`, `sbatch --dependency=afterok:<id>`).
- **Reload configs.** When a chain needs `config_reload.yml`, the plan names the path that `submit` will write.
- **`scheduler: "local"`** produces a single bash script. `submit` launches it detached with `setsid`, sending its
  output to `<log_dir>/<job_key>.log`.

**`submit`** `{"plan": Plan, "created_by": "mcp"}` → `{run_id, run_dir, jobs: [{index, job_id, job_key}], errors:
[str]}`
1. Re-hash the config. A mismatch is `conflict`.
2. Create the run directory, `config.yml`, `scripts/` and `run.json`, and append to the ledger.
3. Submit jobs in order, chaining dependencies.
4. Append `run.created` and `job.submitted` events.

If job *k* fails, earlier jobs stay submitted and recorded, and `errors` explains what happened.

**`adopt`** `{"save_loc", "config": null, "kind": "train", "name": null, "job_ids": [], "scheduler": "pbs"}` →
`{run_id, run_dir}`

Registers runs that were started before the ledger existed.

**`check`** (heavy) `{"config": abs|null, "yaml": str|null, "deep": false}` → `{"report": _Report.to_dict(),
"derived": {"channels_in", "channels_out", "grid", "steps_per_epoch", "n_jobs", …}}`
- Derived values are best-effort: leave out what you can't compute.

**`components`** (heavy) `{"kind": null|str, "key": null|str}`
- With no key: `{"kinds": {"models": [keys], "trainers": [...], "datasets": [...], "preblocks": [...],
  "postblocks": [...], "losses": [...], "metrics": [...]}}`.
- With a key: `{"kind", "key", "class", "module", "doc", "params": [{name, default, annotation, required}]}`.

**`build_config`** `{"state": {…_begin state dict…}, "path": abs, "write": false}` → `{"yaml": str, "path",
"written": bool}`

Uses `_begin._build_config` plus the same dumping `_begin` does.

**`docs`** `{"page": null|str}`
- With no page: `{"pages": [names]}`.
- With a page: `{"page", "text"}`.
- Pages come from `docs/source/*.md` in the installed repo (`_repo_root()`).

**`render`** (heavy, optional in v1) `{"config", "fields": [...], "level": 0, "checkpoint": null,
"sample_date": null, "denorm": true, "output_dir": null}` → `{"files": [abs png paths]}`

May return `unsupported`.

---

## 6. Laptop side

### 6.1 Settings: `$CREDIT_MCP_HOME` (default `~/.credit-mcp`)

```
config.yaml       hosts (below) and options
cache.sqlite      the RunCache (WAL mode)
token             the bearer token for the HTTP faces (created with mode 0600 if missing)
```

```yaml
default_host: casper
hosts:
  casper:
    transport: ssh                  # ssh | local
    ssh: casper                     # alias or user@host
    python: /glade/u/home/u/.conda/envs/credit/bin/python
    env: {}                         # extra env for remote verbs (e.g. CREDIT_HOME for tests)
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
```

### 6.2 SSH transport

- **Every remote command:**
  `ssh -T -o BatchMode=yes -o ControlMaster=auto -o ControlPath=$CREDIT_MCP_HOME/cm-%C -o ControlPersist=<control_persist> -o ServerAliveInterval=15 -o ServerAliveCountMax=3 <ssh> <python> -m credit.remote <verb>`,
  with env assignments prepended through `env K=V …`.
- **`BatchMode=yes`.** MCP never handles credentials. If there's no live master and key-based auth fails, the
  command fails fast, and core reports `needs_login` along with the exact command the user can run in a terminal
  to open the master: `ssh -o ControlMaster=yes -o ControlPath=… -o ControlPersist=… -fN <ssh>`.
- **Connection status:** `ssh -O check -o ControlPath=… <ssh>`.

### 6.3 Local events (the bus, SSE, MCP subscriptions)

```json
{"seq": 1042, "run_id": "train-…", "host": "casper", "ts": "…", "type": "train.progress",
 "src": {...}, "data": {...}}
```

- **`seq`** is a laptop-local monotonic integer, stored in the cache. It is the SSE `id` and the MCP event cursor.
- **Remote events** are passed through with their `type`.
- **Synthetic types** core adds:
  - `run.added` `{}`
  - `run.updated` `{state, health, as_of}`, when a snapshot's state, health, progress or latest epoch changes
  - `sync.completed` `{host, as_of, runs}`
  - `connection.changed` `{host, status}`
  - `log.appended` `{job_key, text}`
  - `log.frame` `{job_key, frame}`
  - `csv.rows` `{columns, rows, first_row, reset}`

### 6.4 Identifiers on the MCP surface

- **Runs** are addressed by `run_id` alone. It's globally unique, and core knows each run's host.
- **Event cursors** are local `seq` values.
- **Plans** are addressed by `plan_id`: `plan-<12 hex>`, held in the cache with a TTL.

---

## 7. Amendments log

The orchestrator appends changes here. Implementers re-read this section before reporting, and before relying on a
detail they first read some time ago.

### Amendment 1 (2026-10-30, after contract review). Supersedes the sections it names.

**A1.1 Path scope (§5.2), replacing it entirely.**
- **Static roots:** `$HOME`, `$SCRATCH`, `$WORK`, `$PSCRATCH` (when set), `/glade/work/$USER` and
  `/glade/derecho/scratch/$USER` (when they exist), and the entries of `CREDIT_REMOTE_ALLOW`.
- **Ledger roots.** A ledger entry's `run_dir`, `save_loc` and config directory count as roots only if they already
  lie inside a static root. `adopt` rejects a `save_loc` or `config` outside the static roots (`forbidden_path`).
- **Path checks** are done on the `realpath`.
- **`read`, `ls` and `logs`** deny any path with a component that starts with `.`, with one exception:
  components under `<save_loc>/.credit/runs/`.
- **`ls.pattern`** is an fnmatch pattern on entry names and must not contain `/`.
- **`write`** accepts only `.yml`/`.yaml`, never under `$CREDIT_HOME` or any `run_dir`, and never in a
  dot-directory.

**A1.2 `plan`/`submit` (§5.4): no laptop-supplied shell, and idempotent.**
- **`plan` takes an optional `run_id`.** If it's absent, `plan` generates one.
- **Planning is deterministic:** the same request with the same `run_id` and the same config bytes produces the
  same scripts.
- **`plan` results gain three fields:**
  - `"request"`: the full plan request echoed back, including `run_id`
  - `"scripts_sha256"`: one entry per job, in order
  - `"log_dir"`
- **New `submit` request:** `{"request": <plan request incl. run_id>, "scripts_sha256": [...], "config_sha256",
  "created_by"}`.
- **What `submit` does:**
  1. It re-plans from `request` and returns `conflict` if `config_sha256` or any script hash differs.
  2. It creates `run_dir` with `exist_ok=False`. If `run_dir` already exists, it returns the recorded jobs with
     `"already_submitted": true` and submits nothing.
  3. It creates `log_dir`.
  4. It appends `job.submitted` to `events/submit.jsonl` **immediately after each successful `qsub`/`sbatch`**,
     before moving on. `submit.jsonl` is authoritative whenever `run.json` lags.
- **Scripts and reload configs.** Scripts run `<run_dir>/config.yml`, the snapshot. Chain jobs 2..N run
  `<run_dir>/config_reload.yml`, which `submit` writes. Nothing writes `<save_loc>/config_reload.yml` any more on
  the MCP path. The CLI's `credit submit` uses the same run-dir copies.
- **Purity.** `plan` creates no files or directories. All five builders' `os.makedirs` calls (`_submit.py` ~274,
  636, 836, 918, 1166) and `_qsub`'s `pbs_scripts/` write move to submit time.
- **A plan without a `pbs:`/`slurm:` block** works from `options` alone. If something is missing, the verb returns
  `config_error`, never `sys.exit`.
- **The torch budget:** `plan` for rollout must not import `credit.trainers.rollout_utils` or anything else heavy.
  Leave out what can't be computed cheaply.
- **`created_by`** appears only in `submit`.

**A1.3 Public, mergeable cursors (§5.3), replacing the cursor shape.**
- **Shape:**
  ```json
  {"run": {"mtime", "size"}, "events": {"<file>": off}, "csv": {"rows", "size", "mtime", "header_sha", "first_row_sha"}, "logs": {"<job_key>": {"path", "off", "size"}}}
  ```
- **Core may read cursors** and merges two of them by taking the max per key. Logs and csv merge by the entry with
  the larger `off` / `rows`.
- **Every returned event carries `"file"` and `"off"`** (the byte offset where its line starts). Core stores events
  with `UNIQUE(run_id, file, off)`, so overlapping sync and follow deliveries dedupe.
- **`RunDelta.run`** is present when `cursor.run` is null or the mtime or size changed.

**A1.4 Batch scripts and markers (§1, §4.2).**
- **`CREDIT_JOB_KEY`** is computed *in the script*: `${PBS_JOBID%%.*}`, `$SLURM_JOB_ID`, or `local-$$`.
- **Scripts export** `PYTHONUNBUFFERED=1` and `CREDIT_RUN_DIR`/`CREDIT_RUN_ID`/`CREDIT_JOB_KEY`, plus any
  `CREDIT_EVENTS_*`.
- **The launch command runs in the background (`&`) and the script `wait`s on it**, so the TERM trap fires
  promptly.
- **The trap** appends `job.signaled {signal}`, forwards TERM to the child, waits, then appends
  `job.exited {code}`.
- **Readers treat `job.signaled` with no `job.exited` as terminal.**
- **pbsdsh (Derecho multi-node):**
  - Builders wrap the existing launch block in a function or subshell, so its `exit $status` doesn't skip the
    markers.
  - The per-node scripts export the same `CREDIT_*` variables.
  - pbsdsh logs go to `<log_dir>/pbsdsh_logs/<job_key>/`.
  - `logs`/`sync` read `node_0.out` there while the job runs.

**A1.5 Log reading (§5.4 sync `logs`, `logs`, `follow`).**
- Normalize `\r\n` to `\n`.
- **`off` advances** to the position after the last `\n` or `\r`, whichever is later.
- **Skipping ahead.** When the cap forces a skip, drop the first partial segment.
- **Reset.** If `size < off`, restart from 0 and set `reset: true` on that log entry.
- **`current_frame`** is the text after the last `\r` that follows the last `\n` (it may be truncated to 4096
  bytes).

**A1.6 CSV (§5.4).**
- Return `csv: null` **without advancing** if the file's last line is unterminated, or if its mtime is less than
  2 s old.
- Return all rows with `reset: true` if `header_sha` or `first_row_sha` changed, or if the row count shrank.

**A1.7 Resume.**
- **The request.** `plan.options` gains `"resume_from": "<run_id>"`.
- **The result is a new run** whose `run.json` and ledger entry carry `"parent_run_id"`. Its config is the parent's
  `config.yml` snapshot, with `reload` forced.
- **`chain` defaults to `ceil((epochs_total − last CSV epoch) / epochs_per_job)`**, with a minimum of 1.
- **Laptop side.** `RunSnapshot` gains `parent_run_id`. `resume_run` returns a `Plan` like any other.

**A1.8 State derivation**, shared by `credit status` and core's health, applied in order:
1. **`cancelled`** if a `run.cancelled` event exists.
2. **`running`** if any job is running (PBS `R`/`E`).
3. **`queued`** if any job is queued or held. A PBS `H` with `Hold_Types` containing `s` is waiting on its
   dependency: note it, but treat it as queued.
4. Otherwise, look at the last job that has a `job.started` marker or an exec host:
   - **`completed`** if it exited 0, and either the kind isn't `train` or the last `train.stopped.reason` is
     `completed` or `early_stop`.
   - **`stopped`** if it was signaled, or if `train.stopped.reason` is `epochs_per_job` with no later job pending.
   - **`failed`** if its exit code is non-zero, or an `error` event came from that job.
   - **`unknown`** otherwise. This includes a run with no jobs started, where every job is `gone`.

`lost` requires a `process.started` event in the current job.

**A1.9 Sync volume (§5.4 `sync`).**
- **Replaced:** `skip_progress_on_backfill` is gone. Use `"progress": "all" | "latest" | "none"` (default `"all"`)
  and `"max_bytes"` (default 4 MB).
  - `latest` keeps only the last `train.progress` and the last `train.vars` per file, but advances the cursor to
    the end.
  - `none` drops both, and also advances the cursor.
  - `all` returns lines up to `max_bytes`. When that cap is hit, `RunDelta.more` is `true` and the cursor stops at
    the last returned line.
- **Core's policy:**
  - Use `latest` for the first sight of a run and for gaps longer than 1 h; charts then come from `history`.
  - Use `all` otherwise.
  - Sync a run before opening or reopening its follow channel.

**A1.10 `qstat` parsing.**
- Parse stdout whatever the exit code; ids missing from `Jobs` are `gone`.
- **State mapping:** `E` → running; `F` → finished; `W`/`T`/`M` → queued; `S` → held.
- **Fields:**
  - `exit_status` comes from `Exit_status`. Values of 256 and above mean a signal; negative values are PBS codes.
  - `exec_host` is the part of `exec_host` before the first `/`.
  - `walltime_limit` comes from `Resource_List.walltime`.
  - `walltime_used` comes from `resources_used.walltime`.
  - `estimated_start` comes from `estimated.start_time`: ctime format in the server's local time, converted to UTC.
  - Add a `hold_types` field.
- **If stdout isn't valid JSON**, fall back to parsing the `qstat -x -f` text form.
- **Fixtures** for tests are hand-written from the PBS Pro docs. Mark them `# unverified against Derecho`.

**A1.11 Clean stdout.**
- **On entry**, `credit.remote` dup2s stdout onto stderr. It writes each response on the saved fd as one line,
  `\x1eCREDIT\x1e<json>\n`. `follow` writes every frame the same way.
- **Clients** take the last sentinel line (or, for follow, every sentinel line) and ignore everything else, such as
  `.bashrc` noise.
- **`SystemExit` raised by reused CLI helpers** becomes `config_error`, with any captured message.
- **Invoke as `python -P -m credit.remote <verb>`.** Core shell-quotes every argument it sends over SSH.
- **DESIGN §5.5's claim** that a non-login exec skips `.bashrc` is wrong (sshd-launched bash reads it). The sentinel
  is the fix.

**A1.12 Two laptop processes (§6), replacing the proxy idea.**
- **One owner.** The process that holds `flock` on `$CREDIT_MCP_HOME/owner.lock` is the owner. Only the owner runs
  follow channels and background syncs. The first process started takes the lock; a later one runs as a non-owner.
- **Both** may run on-demand syncs; event dedupe makes overlap harmless.
- **The cache:** SQLite in WAL mode with `busy_timeout=5000`. Writes use `BEGIN IMMEDIATE`. `seq` is an
  `INTEGER PRIMARY KEY AUTOINCREMENT`.
- **Cross-process delivery.** `subscribe` in any process polls the cache for `seq > last` every 0.5 s, in addition
  to in-process wakeups. That's how events written by the owner reach a non-owner's subscribers.
- **Lock handoff.** When the owner exits, a non-owner retries the lock every 10 s and takes over.

**A1.13 Shared GLADE home.**
- **Sites.** Profiles whose `hello.credit_home` realpaths match (plus `hello.user`) form a *site*.
- **The ledger is synced once per site**, through the first connected profile.
- **A run's `host`** is the profile that first discovered it. Any profile in the same site may serve that run's
  verbs.

**A1.14 Ledger appends.**
- **Writers** append under `fcntl.lockf` on `index.jsonl.lock`.
- **Readers** skip complete lines that don't parse.
- **If `ledger_offset > size`**, return everything from 0 with `"ledger_reset": true`.

**A1.15 Non-finite numbers.**
- **Encoding:** NaN and ±Inf are encoded as the strings `"NaN"`, `"Infinity"` and `"-Infinity"`.
- **Where:** in every event (`EventSink` sanitizes), in CSV rows and in every response. Write with
  `json.dumps(..., allow_nan=False)` after sanitizing.
- **Laptop side:** models serialize them the same way (`ser_json_inf_nan="strings"`).

**A1.16 SSH (§6.2).**
- **Reuse the user's own master** when one is configured: read `controlpath` from `ssh -G <alias>`; if it is set
  and not `none`, use it.
- **Otherwise** use `/tmp/credit-mcp-<uid>/%C`. The directory has mode 0700. (macOS caps socket paths at 104 bytes.)
- **Verbs** use `ControlMaster=no` plus `BatchMode=yes`.
- **Only `login_command`** uses `ControlMaster=yes -fN`.

**A1.17 HTTP auth (faces).**
- **Accepted credentials:** `Authorization: Bearer <token>`, or a cookie `credit_studio` (HttpOnly,
  SameSite=Strict, Path=/). `/login?t=<code>` redeems a one-time login code (in memory, single use, 10 min),
  sets the cookie and redirects to `/`. The long-lived token is never accepted in a URL (Trial S2 finding:
  printing it put the token in terminals and chat). `POST /api/login-link` (authenticated) mints a new code.
- **`?token=` query authentication is not accepted.** EventSource uses the cookie.
- **The token** is never logged or echoed. Compare it with `hmac.compare_digest`.
- **Requests rejected:**
  - any request whose `Host` is not `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`
  - non-GET requests with an `Origin` other than that host
- **What `credit-studio` prints:** a one-time `/login?t=<code>` URL, on stdout. Enter in that terminal prints
  another; so does `POST /api/login-link` from a browser session (A9: never for the token).

**A1.18 New remote verbs (§5.4). `hello` also returns `repo_root`.**
- `diagnose {run_id, job_key|null}` → `{job_key, exit_status, signal, traceback, banners: [str], excerpt}`
  - It scans the whole job log (capped at 64 MB, read from the end), plus the pbsdsh `node_*.out` files.
  - It returns the last Python traceback and any known banner lines (`DATA LOADING HANG DETECTED`, `CUDA out of
    memory`, `RendezvousConnectionError`, …).
- `outputs {run_id}` → `{checkpoints: [{path, size, mtime}], forecast_dir: str|null, files: [{path, size, mtime}],
  truncated}`
  - The forecast dir comes from the snapshot config's `inference.save_forecast` (gen2) or `predict.save_forecast`.
  - It lists at most 2000 files.
- `examples {name|null}` → `{"examples": [names]}` or `{"name", "text"}`, from `<repo_root>/config/gen_2/examples`.
- `convert {"config", "output", "answers": {...}}` → the non-interactive `credit convert -y` path. It may return
  `unsupported` in v1.

**A1.19 Smaller fixes.**
- A follow `error` frame carries `run_id`.
- `train.vars` aligns to the latest `metrics.schema` *in the same file*.
- A partial submit is reported in `RunSnapshot.error` as `{"code": "partial_submit", …}`.
- An atomic `write` keeps the existing file's mode and group, and writes to the realpath target, so a symlink
  isn't replaced.
- CONTRACTS supersedes DESIGN wherever names differ.

### Amendment 2 (2026-10-30, from faces integration)

**A2.1 `needs_login`.** A `ServiceError(code="needs_login")` carries `data={"host": <profile name>,
"login_command": <exact command>}`.

**A2.2 Construction.** `credit_mcp.core.service.Service(home: Path | None = None)`. With `home=None` it reads
`$CREDIT_MCP_HOME`, falling back to `~/.credit-mcp`. `credit_mcp.core.settings` exports `load_settings`,
`ensure_token` and `HostProfile`; faces' `cli.py` imports them.

**A2.3 `subscribe` and follow channels.** Only explicit `run_ids` cause follow channels to open. The call
`subscribe(run_ids=None, …)` (all runs) never opens follow channels.

**A2.4 Non-finite numbers in MCP `structuredContent`** are `null`, because the SDK client validates it against the
`number` output schemas. Text summaries say "nan". The A1.15 strings still apply to the JSON API, SSE, the cache
and `credit.remote`.

**A2.5 `ServiceAPI.read_example(name, host=None) -> str`.** Backed by the remote `examples {name}` verb. It serves
the resource `credit://examples/{name}`.

### Amendment 3 (2026-10-30, from faces review)

**A3.1 `render` never submits jobs.** It renders on the host where `credit.remote` runs (the login node), or
returns `unsupported`. Faces annotate `plot_fields` as writes-only, not spending.

**A3.2 Spending confirmation.**
- When the client supports elicitation, `start_run` returns an `input_required` confirmation: "Submit N job(s),
  ~X GPU-hours, to <target>?". The run starts only after the user accepts.
- Without elicitation, `start_run` relies on the host's per-tool approval.
- No tool result lists `start_run` in its `next` hints.

**A3.3 MCP subscriptions to run sub-resources** match by URI *without the query*. Faces publish
`resources/updated` for every exact URI a client subscribed to, query included.

### Amendment 4 (2026-10-30, reconciling A and B)

**A4.1 Refinements to state derivation (A1.8).** `credit status` and core must agree on these.
- **Terminal markers override a stale scheduler.** A job with a `job.exited` or `job.signaled` marker isn't
  running, whatever a cached scheduler state says.
- **`run.cancelled` with scope `pending`** doesn't preempt `running`. It means `cancelled` only once no job is
  running or queued.
- **Train jobs from CREDIT without the event sink.** If a train job exited 0 and there is no `train.stopped` event
  from that job:
  - the run is `completed` when the CSV's last epoch + 1 ≥ `epochs_total`
  - otherwise it is `stopped` (the epochs-per-job budget for this job is used up)
  - with no CSV at all, it is `unknown`
- **Epochs done = last CSV `epoch` value + 1.** The CSV epoch is 0-based. Resume chains (A1.7) use the same count.

**A4.2 Cursor merge on reset.** When a delta carries `csv.reset` or `logs[k].reset`, core stores that part of the new
cursor as-is instead of taking the max.

**A4.3 Smaller decisions**, recorded as built:
- `Logs` and `Outputs` carry `stale`.
- SSH adds `-o ConnectTimeout=<connect_timeout_s>`.
- `connection.changed` statuses are `connected | reconnecting | needs_login | unreachable | closed | local`.
- `run.updated` data includes `detail`.
- **Stale fallbacks.** Reads fall back to stale cached data on `needs_login`, `unreachable`, or a crashed or
  `internal` verb. Other errors raise.
- **`max_bytes`** is one budget per sync response.
- **`write` without `if_sha256`** means the file must not exist.
- **`build_config` with `write: true`** refuses to overwrite.
- **The local scheduler** runs one job; asking for more produces a plan warning.
- **`convert`** returns `{output, yaml, written, sha256}` when it's supported.

### Amendment 5 (2026-10-30, from review #3 and the orchestrator's end-to-end run)

**A5.1 Scope covers every path in a request.**
- **Which paths:**
  - `plan`/`submit` `request.config` (unless resuming, which uses the parent's snapshot)
  - `adopt`'s `save_loc` and `config`
  - `outputs`' `save_loc` and `forecast_dir`
- **The check:** every one of them goes through the same resolver as `read`, including the dot-component rule. A
  config must also be `.yml`/`.yaml` and parse to a mapping.
- **YAML errors** report only the problem plus line and column, never the snippet.
- **Size caps:** `read` reads at most 8 MB per call, and `logs` with `grep` scans at most 4 MB of text.

**A5.2 Job scoping.** When judging a job, take its `train.stopped` and `error` events only from that job's
`<job_key>.proc.jsonl`.

**A5.3 Resumed parents.** A run that is the `parent_run_id` of another ledger run is never judged by the no-sink CSV
rule (A4.1). It is `completed` only through its own `train.stopped` with reason `completed` or `early_stop`;
otherwise it is `stopped` or `failed` from its markers.

**A5.4 CSV pending and finalization.**
- **The flag:** `RunDelta` gains `csv_pending: bool`. It is true when `training_log.csv` exists but was withheld
  (unterminated last line, or mtime under 2 s old).
- **Core resyncs:** if `csv_pending`, core resyncs that run about 3 s later, *even if the run is terminal*.
- **Finalization:** a run is *finalized* after a sync in which all its jobs are terminal and `csv_pending` is
  false. From then on, core ignores the CSV and log parts of its deltas, so a later run reusing the `save_loc`
  can't overwrite a finished run's history.
- **Resets** (A4.2) are accepted only if the delta's CSV `mtime` (or log size and path) isn't older than what is
  stored.

**A5.5 Submit intents and recovery.**
- **Before each `qsub`/`sbatch`**, `submit` appends `job.submitting {index}` to `submit.jsonl`, and names the job
  `<run_id>-<index>` (`-N` / `--job-name`).
- **On a retry of an `already_submitted` run:**
  - Jobs with no intent are submitted now.
  - A job with an intent but no `job.submitted` is reported as `{"code": "partial_submit", "job_name": …}`, and
    nothing is resubmitted for it.
- **`submit_job` times out** after 120 s.
- **Job ids** are the last stdout line that matches `^\d+(\[\d*\])?\.\S+$` (PBS) or `^\d+$` (SLURM).

**A5.6 Validation.**
- `adopt` `job_ids` must match `^\d+(\[\d*\])?(\.[\w.-]+)?$`.
- Local `cancel` checks that the process still belongs to the run (start time or `CREDIT_RUN_ID` in its
  environment) before signalling.
- `plan` rejects a `save_loc` or config path that contains whitespace.
- A resume with nothing left to train returns `config_error` ("nothing left to train").

**A5.7 Log identity.** If a job's log path changes (for example from `.o` to `pbsdsh node_0.out`), the log part
carries `reset: true`.

**A5.8 The shared state fixture:** `cmd/miles-credit/tests/data/state_cases.json`, a list of cases shaped like this:
```json
{"name": "...", "kind": "train",
 "run": {"jobs": [{"index": 1, "job_key": "101"}], "epochs_total": 30, "epochs_per_job": 10, "cancelled": null},
 "events": [{"file": "101.proc.jsonl", "type": "train.stopped", "data": {"reason": "epochs_per_job", "epoch": 9}}],
 "scheduler": {"101": {"state": "finished", "exit_status": 0}},
 "csv_last_epoch": 9, "has_child": false,
 "expect": "stopped"}
```
- **Who runs it:** `credit.runs.derive_state` (through a test in miles-credit) and core's derivation (through
  `tests/core/test_shared_states.py`, which reads the file from the sibling checkout and skips if it's missing).
- **What it covers**, at minimum:
  - every A1.8, A4.1 and A5.2–A5.3 rule
  - a stale R with an exit marker
  - pending-cancel while running
  - job 2 crashing before its sink after job 1 hit `epochs_per_job`
  - no sink with a partial CSV
  - a resumed parent

### Amendment 6 (2026-10-30, from the final review)

**A6.1 Exclusive submit.**
- `submit` holds `fcntl.lockf(LOCK_EX | LOCK_NB)` on `<save_loc>/.credit/runs/<run_id>.submit.lock`, taken before
  `create_run`, for the whole call.
- **If the lock is busy**, it returns `conflict` ("submit in progress; sync the run and retry").
- **Core's `submit` timeout** is `60 + 130 × len(jobs)` seconds.
- **After a `submit` timeout or `unreachable`**, core syncs the run before allowing another `start_run` of the same
  plan. If the run now exists, it returns the run's snapshot.

**A6.2 `submit.jsonl` is authoritative for jobs.**
- `runs.jobs_of(run_dir, record)` merges `job.submitted` events into `record["jobs"]`.
- Every reader of a run's jobs uses it: `cancel`, `sync`/`follow`, scheduler queries, `logs`, `outputs`,
  `diagnose`, `credit status`, and the state derivation.
- A resumed submit rewrites `run.json` from the merged view.

**A6.3 New submit-side events** (as built): `job.submitting {index, job_name}` and `job.submit_failed {index,
error}`. A refused job may be resubmitted on retry; an unresolved intent becomes `partial_submit`.

### Amendment 7 (S2: the studio owns the HPC session; DESIGN §10.2)

**A7.1 Transports.** `HostProfile.transport` is one of:
- **`inproc`**: the default for new SSH hosts. An `asyncssh` connection held in memory by the owner process. There is
  no ControlMaster socket, and nothing is written to disk except `$CREDIT_MCP_HOME/known_hosts`.
- **`ssh`**: OpenSSH with ControlMaster, the trial mechanism. Opt-in only (`credit-mcp add-host --openssh`), with a
  warning that any same-user process can use the socket.
- **`local`**: unchanged.

Existing `ssh` profiles keep working. `doctor` recommends switching them.

**A7.2 Login.** Only the studio can log in to an `inproc` host. It relays keyboard-interactive prompts (password and
Duo) to the Connect dialog.
- `POST /api/hosts/{host}/login` → `{"login_id", "state", "prompts": [{"prompt", "echo"}], "instructions",
  "host_key": {"fingerprint", "type"}|null}`. `state` is one of `prompt | confirm_host_key | connected | failed`.
- `POST /api/hosts/{host}/login/{login_id}` with `{"responses": [str]}` or `{"trust_host_key": true}` → the same
  shape.
- `POST /api/hosts/{host}/logout` closes the connection.
- **Host keys** are trust-on-first-use with explicit confirmation. They are stored in
  `$CREDIT_MCP_HOME/known_hosts` (0600). A changed key fails the login with a clear error and is never auto-accepted.
- **Credentials are never logged, stored, echoed, or put in an exception message.**
- **A login id expires** after 5 minutes, or after one failure.

**A7.3 Delegation.**
- **The discovery file.** While serving, the studio writes `$CREDIT_MCP_HOME/studio.json`
  `{"url", "pid", "started"}` (0600), and removes it on exit.
- **`POST /api/remote/{host}`** with `{"verb", "request", "timeout_s"}` runs one `credit.remote` verb over the
  studio's session and returns the remote response object unchanged. `follow` is not delegated; only the owner
  follows (A1.12).
- **A stdio `credit-mcp` with an `inproc` host never opens SSH itself:**
  - If `studio.json` names a live studio, it sends its verbs there, authenticated with the bearer token.
  - Otherwise every HPC-bound call returns `needs_login`, with
    `data.login_hint = "Open CREDIT Studio (run: credit-studio) and connect to <host>"` and `login_command: null`.
- **`connection_status` for `inproc`:** `connected` (with `master_age_s` = the session's age) or `needs_login`.

**A7.4 Residual risk, stated.** The studio token, readable by same-user processes, grants `credit.remote` verbs
through the studio. That is no shell, and S4 adds budgets on the HPC side. This is the same reach the `/mcp`
endpoint already has with that token.

**A7.5 The studio takes ownership** (as built; extends A1.12).
- If Claude's stdio process started first, it holds the owner lock. A lone stdio owner can't log in an `inproc` host
  (it has no UI), so when that owner has `inproc` hosts and no session, and a live studio appears, it releases the
  lock (checked every 2 s).
- While a studio is live, non-studio processes don't retry the lock. The studio retries every 1 s.
- Login is allowed in the owner or the studio. Anywhere else it raises `unsupported`
  ("log in from CREDIT Studio").
- The host key is confirmed before the first credential prompt.
- `/api/remote` accepts verbs matching `^[a-z][a-z0-9_]{0,63}$`, refuses `follow`, and caps `timeout_s` at 4 h.

**A8 Self-sandboxing (DESIGN §10.3, S3; as built, revised after review).**
- **Who.** `credit-mcp serve` (and bare `credit-mcp`) and `credit-studio` call `core.sandbox.ensure_sandboxed`
  right after parsing arguments. The CLI module imports only the standard library, and `core.sandbox` adds only
  yaml, so no other dependency loads before confinement. The other CLI commands (`doctor`, `hosts`, `add-host`,
  `studio-link`) are short, run by the user, and are not sandboxed.
- **How.** They re-execute
  `python -P -c "from credit_mcp.faces.cli import <entry>; <entry>()" <args>` under
  `/usr/bin/sandbox-exec -p <profile>` (macOS) or `bwrap` (Linux). `-P` keeps the working directory off `sys.path`.
- **The environment is an allow-list:** `USER LOGNAME PATH SHELL LANG LC_* TZ TERM NO_COLOR PYTHONPATH
  VIRTUAL_ENV CREDIT_*`, plus `SSH_AUTH_SOCK` in OpenSSH mode. On top of those:
  - `HOME` is set from the password database, not inherited
  - `TMPDIR=$CREDIT_MCP_HOME/tmp` (0700)
  - `PYTHONDONTWRITEBYTECODE=1`
  - `CREDIT_MCP_SANDBOX=seatbelt|bwrap`
- **Fail closed.** The process exits with code 2 and a message when:
  - the marker doesn't match the platform
  - after the re-exec, the process isn't confined by *our* profile. On macOS, `sandbox_check` must report a
    sandbox, and creating a file in `$HOME` must be refused. On Linux, `/` must be mounted read-only.
  - it is already inside another Seatbelt sandbox (macOS can't nest them)
  - a write root would contain the home folder (`CREDIT_MCP_HOME`, a `remote.yaml` root or `CREDIT_REMOTE_ALLOW`
    at or above `$HOME`)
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
- **Known limits, stated:**
  - Seatbelt can't match host names, so the studio may connect to port 22 on any address.
  - Reads outside `$HOME` (`/etc`, `/usr`, `/opt`, `/tmp`) aren't filtered.
  - On Linux, exec and connections aren't filtered, including abstract Unix sockets (X11).
  - launchd job submission through raw mach messages to launchd itself can't be denied without breaking the
    process.

**A9 Approvals and budgets (DESIGN §10.4, S4; as built).**
- **Who approves.** These actions need a person's OK, enforced by our code (not by client `ask` rules):
  `start_run`, `cancel_run`, `adopt_run`, and the config writes `edit_config` (with `write`), `create_config`
  (with `write`), `copy_template` and `convert_config` (`service_api.APPROVAL_ACTIONS`).
  - **For an `inproc` host,** the person approves in CREDIT Studio's browser tab. The MCP tool queues an approval
    and waits up to 240 s with progress notifications. If no one has decided by then, it returns `approval_pending`
    with `data.approval_id` and `approve_url`, and `get_approval(approval_id, wait_s)` picks it up later.
  - **Why not an in-chat form for `inproc`:** the token on disk can call the studio, so anything holding it could
    fake one.
  - **For `ssh`/`local` hosts,** the in-chat elicitation form is used. A client without forms falls back to a
    studio approval.
  - **A resolver's routing marker is never consent.** The SDK wraps a non-`Elicit` resolver value as an
    `AcceptedElicitation`. `_route()` unwraps it, and `_accepted()` is true only for a filled-in form with
    `confirm: true`. This replaces A3.2's rule that a client without elicitation relies on the host's own tool
    approval (the old code passed the marker through as a yes on purpose).
- **Approvals live only in the studio process's memory** (revised after review: they used to be a cache table, which
  any same-user process can write).
  - **Asking:** a process that isn't the studio asks with `POST /api/approvals` `{action, args, requested_by}`
    (bearer or session), and polls `GET /api/approvals/{id}`. Without a running studio the code is `needs_studio`.
  - **Allowed arguments** are listed per action in `APPROVAL_ARGS`, and `confirm_gpu_hours` is never one of them.
    A retried identical request joins the pending one.
  - **Fields:** `approval_id` (`appr-<12 hex>`), `action`, `host`, `args`, `summary`, `state`, `requested_by`,
    `created_at`, `expires_at` (1 h, or the plan's expiry), `decided_at`, `decided_by`, `result`, `error`, and
    `approve_url` (read-only).
  - **States:** `pending` → `running` → `done` | `failed`; also `rejected` and `expired`. Pending approvals end with
    the studio.
  - **The summary is built by the studio:** the plan (scripts, target, GPU-hours, the host's budgets), the edit diff
    (a `write=false` preview), and the run's live jobs. It is never taken from the model's words.
  - **A pin**, kept in the studio and never shown, records what must still hold when the person approves:
    - **For `start_run`:** the plan's `request`, `config_sha256` and `scripts_sha256`. Each shown script must hash
      to its `scripts_sha256`, and HPC re-plans the request and compares. If the stored plan changed since, the
      approval fails with `conflict` and nothing is submitted.
    - **For `edit_config`:** the shown file's sha256, sent as `if_sha256`.
  - **Over budget:** only the per-plan refusal (`data.kind == "per_plan"`) goes back to `pending`, for the person
    to type the GPU-hours. A daily-limit refusal, or one where the GPU-hours can't be estimated, fails the approval.
  - **Events:** `approval.requested`, `approval.decided` and `approval.finished` (local, run_id null). Progress
    notifications while waiting come every 5 s.
- **Studio auth: two kinds.**
  - **`bearer`:** the token in `$CREDIT_MCP_HOME/token` (other credit-mcp processes, `/mcp`).
  - **`session`:** the browser. `/login?t=<one-time code>` now sets a random session id (7-day lifetime) that
    lives only in the studio process. The token itself is no longer accepted as a cookie. A valid session cookie
    wins when both are sent.
  - **Login codes come only from the studio's terminal or an existing session.** A code makes a session, and a
    session can approve, so the token can't get one (revised after review). The codes come from:
    - the start-up line
    - pressing Enter in that terminal
    - `POST /api/login-link`, for a session only

    `credit-mcp studio-link` now only explains this.
  - **Session only (403 `approval_required` otherwise):**
    - `POST /api/approvals/{id}/approve|reject` (body `{confirm_gpu_hours?}`)
    - the login, continue and logout endpoints
    - starting a plan
    - cancel and adopt
    - config writes (`PUT /api/configs`, `edit` with `write`, `create`, `copy-template`, `convert`)
  - **`GET /api/approvals[?states=]` and `GET /api/approvals/{id}`** accept either kind.
  - **`/api/remote/{host}`** refuses the verbs that change HPC state (`submit`, `cancel`, `write`, `adopt`, and
    `build_config` with `write`) for everyone. Those go through an approval.
- **GPU-hour budgets (HPC side, miles-credit).**
  - **`remote.yaml`** takes `budgets: {max_gpu_hours_per_plan, max_gpu_hours_per_day}`. The smallest value across
    files wins. A malformed value counts as 0 and nothing may be submitted.
  - **`hello.policy`** has `budgets`, `budget_errors` and `used_gpu_hours_24h`.
  - **`submit`** (pbs/slurm) refuses with `over_budget`:
    - when GPU-hours can't be estimated
    - when the estimate is over the per-plan limit, unless the request carries `confirm_gpu_hours` ≥ the estimate.
      The studio sends it only after a person typed the number.
    - when the rolling 24 h total would go over the daily limit. There's no override for that.
  - **Accounting** is in `<pw home>/.credit/budget.jsonl`, under an `flock`. It's recorded only while a budget is
    configured.
  - **`credit remote-setup`** takes `--max-gpu-hours-per-plan` and `--max-gpu-hours-per-day`.
- **Plan options are checked on HPC** (miles-credit): only known keys are accepted, and their values are typed and
  newline-free. `env_setup`/`modules` come only from the config. Walltimes are parsed per scheduler (Slurm's bare
  number is minutes), so an option can't add jobs or resources the GPU-hour estimate doesn't see.
- **Residual risk, stated:**
  - **A token holder** can still *ask* for anything, and read everything the verbs allow. It can no longer approve,
    spend, cancel or write.
  - **`ssh`/`local` hosts** use an in-chat form, which a same-user process could answer itself by running its own
    MCP client.
  - **A same-user process that can write `$CREDIT_MCP_HOME`** (an unsandboxed agent shell, say) can change host
    profiles and the cache. S3 keeps credit-mcp's own sandbox from doing so; the host's shell is the user's to
    confine (§10.8).
  - **The `local` scheduler** has no budget (no allocation).
  - **`convert_config`** approvals fail while the remote `convert` verb is unsupported.

### Amendment 8 (2026-11-04, from building the GUI; credit-gui DESIGN §9 gaps 13–15)

- **Log offsets.**
  - **The `logs` verb** (miles-credit) also returns `offset`: the byte offset after the last complete line, the same
    cursor `sync` hands out as `logs.<job_key>.off`. `text` may still end with an unfinished line, which lies past it.
  - **`Logs.offset`** (laptop side, `GET /api/runs/{id}/logs`) carries it. It's null for a `grep` read, and when the
    host doesn't send one.
  - **`log.appended`** data is `{job_key, text, path, start, offset}`. `offset` is the byte offset after `text`;
    `start` is where its bytes begin, or null when they don't follow the previous append of the same file (a reset,
    a cut, another file). Lines collapsed from tqdm frames advance the file without adding text, so one append's
    `start` can be past the previous one's `offset`.
  - **Readers that fetched the log** drop an append whose `offset` ≤ the read's `offset`, keep one whose `start` ≥
    it, and only fall back to matching text for an append that straddles it.
- **`POST /api/plans/{plan_id}/start`** takes an optional body `{"confirm_gpu_hours": number}`. It's still
  session-only; the number is what a person typed, and it's passed to `submit` for a plan over the per-plan budget.
  HPC accepts it when it's at least the estimate; the GUI asks for the estimate rounded up to hundredths.
- **`/login?t=`** answers `200` with a small page that moves on to `/` (`<meta http-equiv="refresh">`, no script,
  `Cache-Control: no-store`), not a `303`. A redirect makes `/` part of the navigation that opened the link, and when
  that came from another site the `SameSite=Strict` cookie isn't sent on it; the page's own navigation is same-site.

### Amendment 9 (2026-11-05, from building the GUI; credit-gui DESIGN §9 gap 12)

- **`RunSnapshot.epoch_tail`** is `{metric, epochs, values}`: the last 50 values of the loss `best` is judged on
  (`valid_loss`, else the first `valid_*loss*` column with a number), oldest first, for sparklines. It ends at
  `latest_epoch`, so a `train.epoch` row the CSV hasn't caught up with is in it. A value is null where the row has no
  number, and NaN stays NaN (A1.15). It's null for runs that aren't `train` and runs with no validation loss yet.
- **MCP tool results leave it out** (null), as they cut `latest_epoch` to its headline columns; `get_run_metrics` has
  every row. The HTTP API (`GET /api/runs`, `GET /api/runs/{id}`) has it.
- **A stored snapshot of a finished run that lacks a `RunSnapshot` field** (stored by an older version) is derived
  again from the cache by `list_runs` and stored, instead of served as it is. A finished run isn't synced again, so
  otherwise it would never get the new field.

### Amendment 10 (2026-11-05, the bridge between agents and the GUI; credit-gui DESIGN §5.10, gap 16)

- **Activity log.** CREDIT Studio keeps an `activity` table in its cache: `ActivityEntry {id, at, actor, kind, text,
  run_id, save_loc, path, host, data, count}`, the newest 2,000. Only the studio process writes it; other processes
  go through its HTTP API.
  - **`actor`** is `user` for the browser session and `agent` for the token. The studio sets it from the
    authentication; the body can't choose.
  - **The studio logs a session's successful actions itself:** `approval.decided`, `run.started`, `run.cancelled`,
    `run.adopted`, `config.saved`, `config.created`, `template.copied`, `config.converted`, `host.connected`,
    `host.disconnected`, `sync`.
  - **`POST /api/activity`** adds an entry `{kind, text, key?, run_id?, save_loc?, path?, host?, data?}`. A session may
    send `view`, `draft`, `draft.discarded`, `log.search`, `cli.copied` and `prompt.copied`; the token only `tool`.
    `text` is at most 300 characters and `data` at most 8 KiB of JSON. The reply is `{id, unseen, latest_user,
    latest_text}`.
  - **Coalescing:** an entry with the same actor and `key` as the newest entry, within 15 minutes, bumps that
    entry's `count`, `at`, `text` and `data` instead of adding a row. It never bumps an entry an agent has already
    read.
  - **`GET /api/activity?limit=&before=`** returns `ActivityPage {entries (newest first), seen_up_to}`.
- **Seen cursor.** `kv['activity.seen']` is the newest user entry an agent has read.
  - **`GET /api/studio/context?mark_seen=1&limit=30`** returns `StudioContext {studio, gui_open, focus, activity,
    unseen, more, seen_up_to}`, where `activity` is the user's entries after the cursor, oldest first. It moves the
    cursor past them unless `mark_seen=0`, and never when the browser session asks.
  - **Without a running studio**, a non-studio process answers `studio: false`, and recording does nothing.
- **Focus.** **`PUT /api/studio/focus`** (session only) sets `StudioFocus {route, view, save_loc, run_id, tab,
  config_path, draft_ops, visible}`. The studio holds it in memory with `updated_at`. `gui_open` means the focus is
  `visible` and less than 75 s old.
- **`POST /api/studio/show`** `{run_id?, save_loc?, tab?, note}` emits a `studio.show` event `{run_id, save_loc, tab,
  note}`:
  - The note is whitespace-collapsed and at most 500 characters.
  - The `tab` is one of monitor, config, launch, results or files.
  - A `run_id` must be known (`unknown_run`).
  - The reply is `{shown, gui_open, studio_url}`. With no studio running, a non-studio process gets `needs_studio`.
- **MCP.**
  - **Two new tools:** `get_studio_context` (read-only; its text says where the user is, their unsaved edits and
    what they did; `untrusted_fields` covers `focus`, `activity[].text` and `activity[].data`), and
    `show_in_studio`.
  - **Every tool call is logged** as an `agent` entry: the tool, plus its id-like scalar arguments (never configs,
    ops or notes).
  - **When the user has unread entries newer than the last hint**, the result gets one extra text block:
    `[CREDIT Studio: the user did N things in the GUI since you last looked (latest: …). Call get_studio_context to
    catch up.]`.

### Amendment 11 (2026-11-05, Claude's guides in the GUI; credit-gui DESIGN §5.10, gap 17)

- **`GuideState {steps, done, skipped, stopped}`**, where `steps` are `GuideStep {id, target, note, save_loc,
  run_id}` with the top (next to click) first. CREDIT Studio holds it in memory; other processes use its HTTP API.
  Every change emits `studio.guide` with the whole state.
- **Targets.** A target is either in `GUIDE_FIXED_TARGETS` (models.py) or matches `experiment`, `tab:<monitor|config|
  launch|results|files>`, `field:<dotted.path>`, `approval:appr-<hex>` or `button:connect:<host>`. Anything else is
  `bad_request`.
  - An `experiment` step needs a `save_loc` or a `run_id`.
  - A `run_id` must be known (`unknown_run`), and it fills in `save_loc`.
  - Notes are whitespace-collapsed and at most 200 characters. A guide holds at most `GUIDE_MAX_STEPS` (12) steps.
- **HTTP.**
  - **`GET /api/studio/guide`** returns the state.
  - **`PUT /api/studio/guide {steps, mode}`**: `replace` (the default) starts over, `push` puts the new steps on
    top, and no steps clears the guide.
  - **`POST /api/studio/guide/pop {id, how: clicked|skipped}`** is session only. It pops only when `id` is the top,
    and logs `guide.clicked` or `guide.skipped` as a user activity entry.
  - **`DELETE /api/studio/guide`** clears it. From the session it sets `stopped` and logs `guide.stopped`.
- **MCP.** `guide_user(steps, mode)` sets it; its description lists the targets. `StudioContext.guide` carries the
  state while one is set or just finished, and `get_studio_context` says which step the user is on.
