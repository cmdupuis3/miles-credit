# CREDIT Studio GUI: design

**Status: draft, 2026-11-04.** This is the browser front end of CREDIT Studio: the screens a researcher uses to
configure, launch, watch and evaluate CREDIT experiments on NCAR HPC.

**Where it comes from:**
- **The sketch,** `CREDIT Studio.html`, an interactive prototype with example data and its own "Design notes"
  view. A copy is in [`sketch/`](sketch/). Open it in a browser; the top bar toggles between the prototype and its
  notes.
- **What has been built since,** in `cmd/credit-mcp`:
  - the studio service, its JSON API and event stream
  - the in-process SSH session
  - approvals and the sandbox

  See [`../credit-mcp/DESIGN.md`](../credit-mcp/DESIGN.md) and
  [`../credit-mcp/CONTRACTS.md`](../credit-mcp/CONTRACTS.md) (the HPC protocol is in
  [`../miles-credit/docs/source/remote-protocol.md`](../miles-credit/docs/source/remote-protocol.md)).

This document keeps the sketch's screens and principles, moves its architecture onto what was built, and lists what
the API still lacks.

---

## 1. What the GUI is for

The sketch's thesis holds:

> The commands are fine. The gaps between them are the problem.

A researcher's day is spent *between* `credit` commands: working out which step comes next, whether a PBS chain is
still alive, whether loss is still falling. Today that means `tail training_log.csv`, `qstat`, TensorBoard and a
lot of path copying.

The GUI is **a home for each experiment**: its stage, its jobs and its curves, with the commands available as
actions. Three jobs, in order of value:
1. **Watch:** is it queued, running, converging, stuck, dead? Why did it stop?
2. **Act:** submit, resume, cancel and edit a config, with the exact plan shown before anything spends allocation.
3. **Start and finish experiments:** create a config, fit scalers, roll out, score.

---

## 2. Principles

Carried over from the sketch:
1. **Every action can show its CLI command,** with a copy button, in exactly one place: its dialog or plan. A
   **Show commands** toggle in the top bar puts the commands back beside every action and panel. The UI still teaches
   the CLI, runs stay reproducible in batch scripts, and support threads can keep saying "run this". Commands that
   are the only way to do something (setup steps, verbs the studio doesn't have yet) always show.
   *(Changed 2026-12-23: showing every command everywhere put 8–9 commands on each Monitor; see
   [`../GUI-DESIGN-REVIEW.md`](../GUI-DESIGN-REVIEW.md).)*

**One rule for every screen: signal on the surface, provenance one click away.** State, what to do next, the curve
and the numbers that move are on the surface. Exact paths, commands, job ids, scripts and data sources are behind a
disclosure, a tooltip or a dialog. Setup and mechanics (the `remote.yaml` folders, how `afterok` works) live in the
host dialog, the empty states and Files.
2. **The files on HPC are the truth.** Every panel is a reader over the run directory, `save_loc` and the
   scheduler. The GUI stores nothing of its own beyond the local cache.
3. **Common things as forms, everything else as YAML.** No schema is invented; config edits round-trip comments and
   anchors.

New, from building the MCP server:

4. **Freshness is visible.** Every number has an `as_of`. When the cache is stale (laptop slept, HPC unreachable,
   login expired), the screen says how old it is and why, instead of going blank.
5. **Nothing spends or writes without a person.** Starting, cancelling, adopting and config writes go through a plan
   or a diff that the user sees first. Requests from Claude arrive in the **Approvals** panel, and only this browser
   session can approve them (CONTRACTS.md, "Approvals").
6. **Text from HPC is data.** Logs, configs and tracebacks are rendered as text, never as HTML, and never acted on
   automatically.

---

## 3. Architecture (as built, and where the sketch differs)

The sketch proposed a `credit ui` server on the login node, reached through an SSH tunnel or JupyterHub's proxy.
What was built instead runs on the laptop:

```
 Browser tab ──────────────┐
 (this GUI)                │ HTTP + SSE on 127.0.0.1:8765, session cookie
                           ▼
                 CREDIT Studio  (credit-studio, Python, sandboxed)
                 ├─ JSON API /api/*, events /events, MCP /mcp
                 ├─ local cache (SQLite): runs, events, metrics, logs
                 ├─ approvals (in memory)
                 └─ in-process SSH session (password + Duo, in the Connect dialog)
                           │ one SSH connection: short verbs + one streaming "follow" channel
                           ▼
 Casper / Derecho login node: python -m credit.remote <verb>   (miles-credit, scoped by ~/.credit/remote.yaml)
                           │ qsub/qstat, reads run dirs, save_loc, logs
                           ▼
 Compute nodes: train_gen2.py writes events, training_log.csv, checkpoints

 Claude (Desktop/Code) ── credit-mcp serve (sandboxed) ──► the same studio, bearer token: can ask, never approve
```

**Why the move:**
- **Laptops sleep.** A server on the laptop holds the cache and serves it when HPC is unreachable. A login-node
  server dies with its session.
- **Credentials stay out of reach.** The 2FA'd session is held in memory by one sandboxed process, so no
  ControlMaster socket or tunnel is left for other processes to use.
- **One service.** The GUI and Claude are two clients of the same API, cache and approvals.

**The sketch's "what has to change first", now done:**

| The sketch asked for | Built as |
|---|---|
| A jobs ledger in `save_loc` | `<save_loc>/.credit/runs/<run_id>/run.json`, `events/submit.jsonl`, and the ledger `~/.credit/runs/index.jsonl` |
| Typed exceptions, not `sys.exit` | `credit.remote` verbs return `{ok, error: {code, message, fix, data}}` |
| Pure script builders | The `plan` verb returns the exact scripts, chain and GPU-hours, and writes nothing |
| Dataclass inputs and outputs | Pydantic models shared by the API and the MCP tools (`credit_mcp/models.py`) |
| ruamel round-trip edits | `edit_config` keeps comments and anchors; `write=false` previews a diff |
| Timing columns and tqdm parsing | `train.progress` events (loss window, lr, grad norm, samples/s, ETA) and the log's current tqdm frame |
| `credit status` | `credit status`, plus the run snapshot with state, health and freshness |
| Token auth on 127.0.0.1 | A one-time login link sets a session cookie; Host and Origin checks; no remote bind without `--allow-remote` |

---

## 4. Concepts the screens use

- **Host:** a configured cluster entry (`casper`). It has a connection state: `connected`, `needs_login` or
  `unreachable`. One Casper login can submit to Derecho with `queue@server`.
- **Run:** one submission (`train-20261104T213902-1dd7`): a chain of jobs, a run directory, events.
  - **States:** `planned · queued · running · completed · failed · cancelled · stopped · unknown`
  - **Health flags:** `ok · stalled · lost · nan · diverging · walltime_risk`
  - A resume is a new run with a `parent_run_id`.
- **Experiment:** what the sketch's rail lists, and what a user thinks in. It is **a `save_loc`**: its config, the
  runs submitted into it (train, resumes, preprocess, rollout), and the files they produced. The API has runs, not
  experiments (§9, gap 1).
- **Lifecycle stage:** Configure → Check → Preprocess → Train → Roll out → Evaluate. Each stage is derived from
  files and runs; the GUI never stores it (§9, gap 2).

  | Stage | Done when |
  |---|---|
  | Configure | the config exists |
  | Check | the last check passed |
  | Preprocess | the scaler file exists, or a preprocess run completed |
  | Train | a train run completed every epoch |
  | Roll out | there are forecasts in `rollout/` |
  | Evaluate | there are scores |

- **Approval:** an action someone (usually Claude) asked for, waiting for this browser session (§6).

---

## 5. Screens

The layout follows the sketch:
- **Top bar.**
- **Experiment rail** on the left.
- **Workspace** in the centre.
- **Drawer** on the right.

It collapses to one column on a phone.

Screenshots of the sketch:

| Monitor, running | Monitor, stopped (with the sketch's Ask drawer) |
|---|---|
| ![Monitor of a running training chain: cards, loss chart, per-variable RMSE, job chain](sketch/monitor-running.jpg) | ![A run stopped at walltime: banner with Resume, and the assistant drawer](sketch/monitor-stopped-ask.jpg) |

| Config | Launch | New experiment |
|---|---|---|
| ![Config: section nav, trainer form, check panel, YAML](sketch/config.jpg) | ![Launch: where, what, resources](sketch/launch.jpg) | ![New experiment wizard, step 1](sketch/new-experiment.jpg) |

### 5.1 Top bar

- **Brand:** "CREDIT Studio".
- **Host chips:** one per host, showing the connection state.
  - `connected` (a green dot and the name; the session's age is in the host dialog) · `needs_login` (amber,
    **Connect** button) · `unreachable` (red, with the reason and the last good sync time).
  - Replaces the sketch's single "derecho6 · login node" chip: the studio is local, and there may be several hosts.
- **Approvals badge:** the count of pending approvals. It opens the Approvals view, and also shows in the tab title
  (`(2) CREDIT Studio`).
- **Sync status:** "updated 12 s ago", or "offline since 09:41". Clicking it syncs now.
- **Show commands:** the toggle from principle 1, kept in this browser.
- **Assistant:** see §5.10.

**Connect dialog** (exists today in the studio's placeholder page):
- On first contact, the host-key fingerprint, to compare with the one the HPC center publishes.
- Then the password and Duo prompts, relayed one by one.
- Nothing is stored. A node that refuses before any prompt (maintenance) is skipped, and if all nodes refuse, the
  dialog quotes the server's message.

### 5.2 Experiment rail

- **New experiment** (primary button).
- **The list:** each experiment has a state dot and two lines: its name, then its state and the one number that
  matters ("Training · 34/100", "Stopped · epoch 20/60", "Trained · best 0.378", "Rolling out · 12/30 inits"). The
  host is added only when experiments span more than one.
  - Sort: experiments that need attention first (failed, stopped, a health flag, an approval waiting), then
    running, then the rest by last update.
- **View all** opens the experiments table (§5.3).
- **Where experiments come from** (the `remote.yaml` roots, and `credit remote-setup` to add folders) is in each
  host's dialog and the empty states, not in the rail. The GUI never widens the roots itself.

### 5.3 All experiments

The sketch's table, trimmed: experiment, status pill (detail in its tooltip) with what needs the person, epochs
(bar), validation-loss sparkline and last value, best validation loss, where (only when there's more than one host),
updated. The heading counts what needs the user ("5 experiments, 1 needs you").

- **Data:** `GET /api/runs` grouped by `save_loc` (gap 1), each with its `as_of`.
- **Sparklines** come from the run snapshot's `epoch_tail`: the validation loss of the last 50 epochs (gap 12). The
  table makes no reads beyond the run list.

### 5.4 Experiment header and lifecycle tabs

- **Name, the state pill** (detail in its tooltip), and **live** or **stale** beside it.
- **Actions:** Cancel… (when the run in view has live jobs), **Launch…** (the stage's launch: Setup → preprocess,
  Training → train, Testing and Inference → rollout), **Paths** (a disclosure with `save_loc`, `config` and the
  resources, copyable), and Ask Claude.
- **Lifecycle tabs** replace the sketch's six-stage strip *and* its Monitor · Config · Launch · Results tabs, which
  mapped onto each other many-to-one and both showed on every tab. *(Changed 2026-12-23.)*

  | Tab | Holds | Stages it carries |
  |---|---|---|
  | **Setup** | where config, check and preprocessing stand (with Preprocess… when needed), then the config editor (§5.6) | Configure, Check, Preprocess |
  | **Training** | the train run's Monitor (§5.5), with a run picker when there are resumes | Train |
  | **Testing** | validation by variable at the best epoch next to the latest; scorecards once `scores` exists (§5.8) | Evaluate |
  | **Inference** | the rollouts, the picked one's Monitor, and its forecasts (§5.8) | Roll out |
  | **Files** | §5.9 | |

  Each tab shows its stages' status as an icon (✓ done, ● in progress, ! needs attention), with the stages' reasons
  in its tooltip. An experiment opens on the tab of its current stage: a running rollout on Inference, training on
  Training.
- **Launch is a dialog, not a tab** (§5.7). Old links (`#/x/…/monitor`, `config`, `launch`, `results`) and older
  `show_in_studio` calls still land on the matching tab.

### 5.5 Monitor (the Training tab)

The sketch's best screen, and phase 1 of the work. *(Trimmed 2026-12-23: the loss chart used to start below the
fold on a failed run.)* The parts, top to bottom: a freshness warning (only when degraded), the banner (only when
something needs the person), three cards, the loss chart full width, per-variable metrics, the log (collapsed). The
same Monitor shows a rollout or preprocess run on Inference and Setup.

**State banner.** One sentence on what's going on and what to do next, built from the run snapshot (`detail`,
`state`, jobs, `stop_reason`, `error`), with a primary action and its CLI. The sketch's examples map one to one:

| State | Banner | Action |
|---|---|---|
| queued | "Job 1 of 8 is waiting in the casper queue · est. start 09:07 UTC · jobs 2–8 held (afterok)" | Change resources · Cancel chain |
| running | (cards only) | |
| stopped (walltime) | "Job 2 of 6 stopped: walltime exceeded during epoch 20. Last checkpoint epoch 19. Jobs 3–6 removed (afterok)." | Resume from epoch 19 (plans a resume) · Why? |
| failed | `diagnose_run` summary: exit code, signal, traceback tail, suggested next | Show log · Resume |
| needs preprocess | "Training needs `standard_scaler.json`; `credit preprocess` fits it." | Set up preprocessing job |
| completed | "Training finished; best validation loss at epoch 94." | Roll out |

A health flag adds a line under the banner:
- `stalled`: no progress for N minutes, while the job is running
- `lost`: the job is gone with no exit marker
- `nan`: the loss is NaN
- `diverging`: the loss is rising
- `walltime_risk`: the job will hit walltime before its epochs finish

**Cards** (three; none before the first epoch, when the banner and the log are the page):
- **Epoch:** 34 / 100, with the epoch in progress as a thin second bar ("epoch 35: 41 % · ~6 min left", live from
  `train.progress`, not from parsing tqdm) and the time left for the whole run when it can be estimated.
- **Validation loss:** the latest and the best ("0.381 · best 0.378 @ 33"), with the trend over the last few epochs
  rather than the epoch-to-epoch change, which flagged normal noise as bad.
- **Job:** 4 / 10 with walltime used of limit, and the **job chain as a segmented bar** (one segment per job, by
  state; job ids in the tooltips). This replaces the sketch's Job chain panel.

The failed banner leads with the diagnosis and its fix. When a finding names a config key (`config_key`, e.g.
`trainer.train_batch_size` for CUDA OOM), the primary action is **Edit train_batch_size** (it opens Setup at the
field); Resume is secondary, since resuming unchanged fails the same way. Info findings that explain PBS mechanics
are left out.

**Loss chart.**
- **Data:** epoch points from `GET /api/runs/{id}/metrics?source=epoch`, plus the in-epoch line from
  `source=progress`.
- **Live updates:** points stream in from `train.progress` on `/events`.
- **Axes:** log y by default (with a linear/full-range toggle), since after warm-up the differences that decide
  anything are a few percent; x fitted to the epochs run, not to `epochs_total` (the Epoch card shows progress).
- **Toggles:** loss / rmse / lr, and a best-epoch marker. Where the data comes from is in the legend's tooltip.
- **Latency:** a point appears about the emit interval plus 1–2 s after the trainer writes it (DESIGN §5.5).

**Per-variable table.**
- **Contents:** variable, latest RMSE (or another metric), and a trend sparkline.
- **Data:** the per-variable columns (`valid_rmse/ERA5/prognostic/3d/temperature`). Use `metrics.schema` and
  `train.vars` events for live values, and the epoch rows for history.
- **Size:** these rows are large, so they're only fetched for this table, with `columns=`. The run snapshot carries
  headline columns only.

**Job chain:** now the segmented bar in the Job card. Each segment's tooltip has the job's index, id and state
(queued · held/afterok · running with walltime · exit 0 · walltime · signal · removed · gone); the current job is
marked.

**Live log.**
- **Content:** the tail of the current job's log, plus the current tqdm frame, which is updated in place.
- **Data:** `GET /api/runs/{id}/logs`, then `log.frame` events.
- **Search:** a grep box that passes `grep=`.
- **Display:** monospace, as text only, with the untrusted-text note when it's shown in an assistant context.

**Freshness:** "live" beside the state pill in the header. Only when degraded, a line at the top of the Monitor:
"stale · cached 4.7 days ago · HPC unreachable", or "needs login · Connect".

### 5.6 Config

As in the sketch:
- **Left:** a section nav (save_loc, data, validation_data, preblocks, postblocks, model, loss, metrics, trainer,
  inference, pbs).
- **Centre:** a form for the common keys of the selected section, with a YAML view of the section.
- **Right:** the check panel.

**Saving** is a reviewed diff:
1. The form or YAML changes build a list of edit ops.
2. `POST /api/configs/edit` with `write: false` returns the diff.
3. The user clicks **Save**, which sends `write: true` with `if_sha256` from the read. If the file changed on HPC
   in the meantime, the save is refused and the user re-reads.

**Comments, anchors and layout survive** (fixed in `configedit`, 2026-11-04):
- A replaced flow list or map (`[a, b]`, `{a: 1}`) stays in flow style.
- Setting an anchored value (`epochs: &epochs 100`) keeps the anchor, and its aliases follow the new value.
- A whole number replacing a float stays a float (`grad_max_norm: 2.0`, not `2`).

One limit remains: JSON can't tell `5.0` from `5`, so a *new* float typed as a whole number is written as an integer.

**What the browser does with YAML.** It parses the file only to compare values. Form and YAML changes become the
smallest list of ops (a list that keeps or grows its length changes element by element), and the studio applies them
to the real file. A section edited as YAML keeps the file's comments on unchanged lines, but comments typed into the
box are not kept. Edits survive switching tabs and experiments; leaving the page with edits asks first. After a
refused save, the same ops can be re-applied to the new file.

**Checking is slower than the sketch assumed.** The sketch ran static checks "in-process on every change". Here the
check runs on HPC: a light verb takes 0.6–1.9 s, and `check_config`, which imports torch from GLADE, took 10–27 s
in the stage 1 trial. A warm per-session worker would remove most of that. So:
- **Static check:** on save, and debounced (3 s idle) while editing, with a spinner and "checked 4 s ago".
- **Deep check** (builds the model): a button, run in the background.
- **Findings** land under the right field, using the dotted `where`.

A laptop-side static check would make this instant (open question 3).

**Gen1 configs** open read-only, with a **Convert** button. Convert is unsupported on the remote side today (gap 6).

### 5.7 Launch (a dialog)

Launching is an action of a stage, not a tab *(changed 2026-12-23)*: Training → Start training or Resume, Inference →
Roll out…, Setup → Preprocess…, and the header's Launch…. Each opens the same dialog with the kind preset. Opened as a
tab on a running experiment, the old Launch defaulted to a fresh training run and planned ~480 GPU-hours at once.
- **What:** train · preprocess · rollout · realtime, plus "Continue from the last checkpoint" for a stopped train run.
  Starting a second training run while one is live says so.
- **Where:** a choice only when more than one host is connected (no disabled "this machine" card).
- **Resources:** GPUs, nodes, walltime, account, queue, chain or parallel jobs.
- **Plan:** where, resources, chain, and the GPU-hours against the budget. The paths, the CLI command and the job
  scripts (one disclosure, a job picker inside) are behind disclosures. **Submit…**.

**What changes against the sketch:**
- **The plan comes from HPC.** Each change (debounced) calls `POST /api/plans`. The plan verb returns the exact
  scripts, chain and GPU-hours that `submit` will use, and writes nothing. The sketch rebuilt scripts in the
  browser; a second builder would drift.
- **Resource fields are validated on HPC.** The same allow-list `submit` applies: no whitespace, newlines or shell
  characters, and walltimes in the scheduler's own format. Errors appear under the field.
- **Budget headroom** comes from `hello.policy.budgets` and `used_gpu_hours_24h`: "0.17 of 50 GPU-h per plan ·
  12 of 200 today".
- **Submit…** opens a confirmation with the plan summary.
  - **Over the per-plan budget:** the user must type the GPU-hours.
  - **Then** `POST /api/plans/{plan_id}/start`, which needs the browser session; the token can't start runs.
  - **On refusal:** a stale plan (`plan_expired`), a changed config (`conflict`) or a budget refusal shows its
    message and fix inline.
- **Resume** prefills from the stopped run (`resume_run`), with the parent shown.
- **Rollout** shows `--jobs N` repeating the work, where the user chooses it (a known CREDIT limit, from the sketch).

### 5.8 Testing and Inference

The sketch's Results, split in two *(2026-12-23)*.

**Testing:** how good the model is.
- **Now:** validation by variable at the best epoch (the checkpoint you'd roll out) next to the latest, with a trend.
  It reads the same per-variable columns as the Monitor's table.
- **Later:** the WeatherBench2 scorecard once a rollout is scored, and the quick look (truth, prediction and
  difference maps for a sample, a field picker and a lead time). Neither exists yet: the remote `render` verb is
  unsupported (gap 4), and there's no scores verb (gap 5). Until then, one line with `credit metrics --netcdf …` and
  `credit plot … --denorm`.

**Inference:** the rollouts.
- **Each rollout:** started, state, progress as inits written ("12 / 30"), and the checkpoint it used, from
  `rollout.progress` events (`RunSnapshot.rollout`).
- **The picked rollout:** its Monitor (banner, cards, log), and its forecasts (count and size, the file list behind a
  disclosure).
- **No rollout yet:** Roll out….

### 5.9 Files

- **The `save_loc` listing,** explained:
  - checkpoints, each with its epoch and kind (latest · ema · best · backup)
  - `training_log.csv` (rows · columns)
  - `model.yml`, `config_reload.yml`, `channel_schema.yaml`
  - `tensorboard/`, `logs/`, and `.credit/runs/`
- **Data:** `GET /api/runs/{id}/outputs` and `GET /api/files`. Text files open in a viewer through
  `GET /api/file`; binaries over 64 KB aren't fetched.
- **Scope:** everything is inside the `remote.yaml` roots. Paths outside them aren't listed (`forbidden_path`), and
  the empty state says how to add a folder.

### 5.10 Assistant

The sketch's "Ask CREDIT" drawer ran `credit ask` with read-only tools, and asked before each bash command.

**Decision: the GUI does not embed an agent in v1. Claude is the assistant, connected through MCP to the same
studio.** Reasons:
- **Prompt injection:** an agent inside the studio would sit inside the privileged boundary while reading logs,
  configs and tracebacks (DESIGN §10.1).
- **Approvals already cover it:** Claude's requests land in the Approvals panel.

**What v1 does instead:**
- **The bridge (below):** Claude can see what the user has open and what they did since it last looked, and can
  point the user at things in the GUI. The studio is the shared workspace; neither side embeds the other.
- **Copy prompt:** "Ask Claude" in the experiment header copies a short prompt. With the bridge it needn't carry
  ids: Claude reads the studio context.
- **Approvals tie back to the run:** they show who asked (`requested_by`), on the run they concern.

#### The bridge between Claude and the GUI (gap 16)

Two actors share one workspace. Neither knows what the other did unless something tells it, so the studio keeps
one **activity log** that both write and both read, and a **focus** record of what the GUI shows now.

- **Activity log.** One table in the studio's cache, entries `{id, at, actor, kind, text, run_id, save_loc, path,
  host, data, count}`. `actor` is `user` or `agent`, and the studio sets it from how the request was authenticated,
  never from the body: only the browser session writes `user` entries, and the token writes `agent` ones.
  - **The user's actions the studio sees itself** (session requests that succeed): approving or rejecting, Submit,
    Cancel, saving a config, copying a template, creating or converting a config, adopting, Connect, Disconnect, Sync.
  - **What only the GUI knows**, reported with `POST /api/activity` (session only, an allowlist of kinds):
    opening an experiment or tab (`view`), unsaved config edits (`draft`, one entry per file, updated as it changes),
    discarding them, searching a log, copying a CLI command.
  - **Claude's tool calls**, recorded by the MCP face: the tool and the ids it was given (never configs or logs).
  - **Repeats coalesce:** an entry that repeats the newest one (same actor and key, within 15 minutes) bumps its
    `count` instead of adding a row. The log keeps the newest 2,000 entries.
- **Seen cursor ("read and flush").** The studio remembers the newest user entry the agent has read.
  `get_studio_context` returns the user's entries after it and moves it (`mark_seen=false` to peek). Entries
  aren't deleted, because the GUI's Activity view shows both actors; flushing is the cursor moving.
- **Telling Claude there's something new.** Every tool result gets one line when the user did something since Claude
  last looked: "[CREDIT Studio: the user did 3 things since you last looked: approved …; call get_studio_context.]"
  It's said once per batch, so it doesn't repeat on every call.
- **Focus.** The GUI sends `PUT /api/studio/focus` (session only) when the route or a draft changes, and every 30 s
  while visible: view, experiment, run, tab, config path, the unsaved edit ops, and whether the tab is visible.
  `gui_open` means a visible report in the last 75 s. Focus lives in memory; it's about now.
- **Claude points, the user decides.** `show_in_studio(run_id | save_loc, tab, note)` sends a `studio.show` event.
  The GUI shows a banner with Claude's note (as text) and an Open button; it never navigates by itself. It changes
  nothing on HPC, so it needs no approval. The result says whether a GUI was open to see it.
- **Claude guides, the user clicks** (`guide_user`, CONTRACTS.md "Guides"). Claude sets a stack of GUI elements to click,
  the next one on top: "open this experiment → Config tab → the num_epoch field → Save".
  - **The halo:** the top step's element gets a gently pulsing halo (a still one with reduced motion), and a small
    bar shows Claude's note, "step 2 of 4", Skip and Stop.
  - **Popping:** clicking the element, or tabbing into a field, pops the step and lights the next one. Each click,
    skip and stop is a user entry in the activity log, so Claude follows along through the usual hint.
  - **When the element isn't on this page,** the bar says where it is and offers "Take me there". In the phone
    layout, it offers to open the experiments menu instead.
  - **Targets are names, not selectors.** Elements carry `data-guide="…"`. There is a fixed list (`nav:approvals`,
    `panel:loss`, `button:save`, …) plus a few patterns: `experiment`, `tab:<tab>`, `field:<dotted.path>`,
    `approval:<id>` and `button:connect:<host>`. The studio refuses anything else, and a GUI test checks that every
    fixed target is marked.
  - **Where it lives:** the studio holds the stack in memory, so a tab opened later picks it up. `push` adds a
    detour on top, and `replace` starts over.
  - **It never acts by itself:** Save and Submit keep their own confirmations, and the person still clicks them.
- **Activity view** (`#activity`): both actors, newest first, with links to the runs they mention and a line
  marking how far Claude has read.
- **Where it runs.** The studio owns the log and the focus. A Claude whose credit-mcp runs as its own process
  (stdio) reaches them through the studio's API with the token, as approvals do. With no studio running there is
  no GUI to bridge to: recording is skipped and the context says so.
- **Trust.** Activity text and focus can carry names and paths from HPC, so `get_studio_context` lists them in
  `untrusted_fields`. Claude's note is shown as text in the GUI.
- **Later: an MCP Apps view.** Claude Desktop already renders the run dashboard (`ui://credit/run-dashboard`).
  Sharing the Monitor components with it puts the same view on both sides (§8).

### 5.11 Approvals

This view exists today in the placeholder page; the GUI restyles it. Each pending approval is a card:

- **Title,** built by the studio ("Submit 1 job, ~0.17 GPU-hours, to casper/casper@casper-pbs (account NVST0001)"),
  with who asked, when, and the expiry.
- **Body by action:**

  | Action | Body |
  |---|---|
  | start | target, resources and config, each job's script (collapsed), and the budget line |
  | edit, create | the diff |
  | cancel | the run and its live jobs *now* (they may differ by the time of approval) |
  | adopt, copy | what will be registered or written |

- **Buttons:** **Approve** / **Reject**.
  - **Over the per-plan budget,** or after an over-budget refusal: a "type 0.17 to confirm" field.
  - **"Running…"** while it executes; then done, or the failure message.
- **The plan is pinned:** if it changed after the card was shown, approval fails with "plan changed since you looked"
  and nothing is submitted.

**Notifications.** A new approval also gets the tab-title count, and an optional browser notification ("Claude wants
to submit 1 job"). Opt in once.

### 5.12 New experiment

The sketch's six steps: Start → Data → Variables & dates → Training → Compute → Review.
- **Three ways to start:** guided setup (`credit begin`), the NCAR ERA5 template (`credit init`), or converting a
  gen1 config (`credit convert`).
- **Beside the form:** a check panel and a live config preview.
- **Data:** `GET /api/examples` (templates), `POST /api/configs/create` (`write: false` to preview, then `write:
  true`), `POST /api/configs/copy-template`, and `/api/system` (detected cluster).
- **The `credit begin` state dict** is the form's model, as the sketch noted. Dataset presets still need extracting
  from `_select_dataset()`'s prompt code (gap 7).
- **The last step** writes the config (session only), then offers **Check** and **Set up preprocessing**.

### 5.13 Empty, loading and error states

| Situation | What the user sees |
|---|---|
| Not logged in to the studio | "Open the link credit-studio printed (or press Enter in its terminal)" |
| No hosts | "Add one with `credit-mcp add-host …`" |
| Host needs login | Connect button, cached data marked stale |
| Every login node refuses (maintenance) | the server's message, quoted |
| No folders set up on the host | "Run `credit remote-setup` on casper" |
| No runs yet | New experiment, or "Adopt a run started outside credit-mcp" |
| A verb error | its `message` and `fix` inline, with the CLI equivalent |

---

## 6. Safety in the interface

What the studio enforces, so the GUI never has to:
- **The browser session** is the only credential that can approve, log in, start, cancel, adopt or write. Session
  ids live in studio memory, and the cookie is HttpOnly, SameSite=Strict and 7-day.
- **Approvals** live in studio memory, pinned to what was shown.
- **Budgets** are enforced by `submit` on HPC.

What the GUI must do:
- **Render HPC text as text.** That means logs, configs, tracebacks, file contents, error messages and approval
  summaries. Use `textContent`, or the framework's escaping; never `innerHTML` with server strings.
- **Load no third-party code at runtime.** Fonts, chart and editor code ship with the studio: the studio's sandbox
  blocks outbound connections, and a strict Content-Security-Policy should forbid them anyway. The sketch loads
  Google Fonts; the GUI self-hosts Archivo and IBM Plex instead.
- **Always confirm.** Even the user's own Launch → Submit shows the plan and a confirmation; it's never one click.
- **Keep the token out of the page.** The page never sees the bearer token, and never puts the session or token in
  a URL.

The studio should also add a CSP header for the GUI (`default-src 'self'`, no inline scripts), which it doesn't send
yet (gap 9).

---

## 7. Visual design

From the sketch, whose palette is drawn from the CREDIT logo (navy wordmark, ocean blue, analysis-chart oranges):

- **Tokens.** Light, then dark (dark is the default when the system prefers it):

  | Token | Light | Dark | Use |
  |---|---|---|---|
  | `--bg` / `--surface` / `--sunk` | `#F2F5F8` / `#FFFFFF` / `#E8EDF2` | `#0A131C` / `#101C28` / `#0C1620` | page, panels, wells |
  | `--fg` / `--muted` / `--faint` | `#0D1F31` / `#4F6377` / `#7C90A2` | (from the sketch's dark block) | text |
  | `--accent` | `#0A4E9B` | lighter blue | primary actions, the current stage |
  | `--ok` / `--warn` / `--err` / `--info` | `#1B7A53` / `#975F00` / `#B5342A` / `#3A6B96` | | states and findings |
  | series `--s1` / `--s2` / `--s3` | `#0A4E9B` / `#D46C17` / `#7356B0` | | train · valid · third |
  | code | `#0F1C2A` bg, `#D3E0EC` fg | same | YAML, scripts, logs |

- **Type:** Archivo (display, condensed) for experiment names and headings; IBM Plex Sans for the UI; IBM Plex Mono
  for paths, ids, commands and code. All self-hosted (§6).
- **Status colours:**
  - running (blue)
  - queued and held (amber outline)
  - completed and scored (green)
  - stopped and failed (red)
  - needs-something (grey)
  - stale data (a hatched badge, not a colour change)
- **Every action can show** its CLI command in mono, with a copy button: in its dialog always, everywhere with Show
  commands on (§2).
- **Layout:**
  - **Desktop:** a 3-column shell (rail · workspace · drawer).
  - **Below 900 px:** the rail becomes a menu.
  - **Below 600 px:** one column, with cards stacked. Monitor stays usable on a phone: checking a run from
    somewhere else is a real use.
- **Accessibility:** keyboard navigation (tabs, rail, approval buttons); state is never shown by colour alone; the
  chart's data is also available as a table.

---

## 8. Front-end stack

**Decided 2026-11-04: (b), a prebuilt TypeScript SPA.** This settles credit-mcp DESIGN open question 1. The
options were:
- **(a) Server-rendered HTMX.** The sketch's notes argued for this: Python only, no Node build.
- **(b) A TypeScript single-page app,** with a typed client and the dashboard reused as the MCP Apps view.

**Why (b), built ahead of time so users never need Node:**
- **The screens are client-side state.** Live charts fed by SSE, an approvals list that changes under the user, the
  Connect dialog's multi-step login, and debounced plan previews. HTMX can do each one, but every one needs custom
  JS anyway.
- **The API exists already.** JSON models are shared with the MCP tools, and TypeScript types can be generated from
  the Pydantic schemas, so the GUI and API can't drift silently.
- **One set of components for the browser and Claude Desktop.** The MCP Apps run dashboard
  (`credit_mcp/faces/static/run-dashboard.html`) becomes a build target of the same Monitor components.
- **No Node for users.** `npm run build` writes static assets into `credit_mcp/faces/static/gui/`, which ship as
  package data and are served by the studio at `/`. Only contributors to the GUI need Node.

**Suggested pieces:**
- **Preact** (small, React API)
- **uPlot** (fast time series, about 40 KB)
- **CodeMirror 6** (YAML, with read-only mode for logs and scripts)
- **Vite** (build)

There are no UI kits; the styles are the sketch's CSS, tokenized.

(a) was set aside: every live screen would need hand-written JS on top of HTMX, and the MCP Apps dashboard could
not share components with the browser.

---

## 9. What the API still lacks

| # | Gap | Needed by | Proposal |
|---|---|---|---|
| 1 | No *experiment* resource: runs only | Rail, all-experiments, stage strip | Done: the studio groups runs by `save_loc` (`GET /api/experiments`, also Claude's `list_experiments`). Still to add: configs with no run yet from a read-only `experiments` verb that scans the `remote.yaml` roots for `*.yml` with `save_loc`, plus `training_log.csv`. |
| 2 | No lifecycle stage | Stage strip, banners | Derived in the studio from runs (`Experiment.stages`). Still to add: file probes (scaler file, `rollout/`, scores), and the probes to `outputs`. |
| 3 | Check is slow remotely | Config live check | Split `check` into static (no torch) and deep. Run the static one often, the deep one on request. See open question 3. |
| 4 | `render` unsupported | Results quick look | Implement `render` on HPC (a PNG per field from the checkpoint, the `credit plot` code). Optionally run it as a short PBS job for big models. |
| 5 | No scores | Results scorecard | A `scores` verb reading `credit metrics` output, plus a "score this rollout" plan. |
| 6 | `convert` unsupported | Gen1 config, New experiment | Implement the remote `convert` (`credit convert` is non-interactive with answers). |
| 7 | Dataset presets live in prompt code | New experiment | Extract them from `_select_dataset()` into data `credit begin` and the API can share. |
| 8 | No fake host for front-end work | Developing the GUI | `credit-mcp replay <run-dir>` and a `fake` host (credit-mcp DESIGN §7). The core's `FakeHPC` is most of it. |
| 9 | No CSP; the GUI isn't served yet | Safety | Serve `static/gui/` at `/` with `Content-Security-Policy: default-src 'self'`. Keep the placeholder page as a fallback. |
| 10 | Run results carry only headline epoch columns | Per-variable table | Already the design: fetch per-variable series with `metrics?columns=` (trial S4). |
| 11 | Notifications for approvals | Approvals | A dedicated `approval.*` SSE subscription exists. The browser Notification API needs only a permission prompt. |
| 12 | ~~Run snapshots carry `latest_epoch` only, not epoch rows~~ | All-experiments sparklines | **Done 2026-11-05** (CONTRACTS.md, "Run state and health"): snapshots carry `epoch_tail`, the last 50 validation-loss values ending at `latest_epoch`. MCP tool results leave it out. |
| 13 | ~~`POST /api/plans/{id}/start` takes no `confirm_gpu_hours`~~ | Launch, Resume | **Done 2026-11-04** (CONTRACTS.md, "Starting a plan"): the start body takes `{confirm_gpu_hours}`, session only. Launch and Resume ask for the estimate, rounded up to hundredths, when a plan is over the per-plan budget. |
| 14 | ~~The log read and `log.appended` carry no byte offsets~~ | Live log | **Done 2026-11-04** (CONTRACTS.md, "Log offsets"): the `logs` verb returns its cursor `offset`, and `log.appended` carries `path`, `start` and `offset`. The GUI drops appends by offset and matches text only for one that straddles the read. |
| 15 | ~~`/login` answers with a 303~~ | Login | **Done 2026-11-04** (CONTRACTS.md, "Authentication"): `/login` answers with a page that moves on with `<meta http-equiv="refresh">`, a same-site navigation, so the cookie is sent even when the link was opened from another site. |
| 16 | ~~No way for Claude and the GUI to know about each other~~ | Working alongside Claude (§5.10) | **Done 2026-11-05** (CONTRACTS.md, "Activity log and focus"): an activity log both actors write and read, with a seen cursor; the GUI's focus; `get_studio_context` and `show_in_studio`; the Activity view and Claude's banners. |
| 17 | ~~Claude can't show the user where to click~~ | Working alongside Claude (§5.10) | **Done 2026-11-05** (CONTRACTS.md, "Guides"): `guide_user`, a stack of `data-guide` targets with a pulsing halo on the top one, popped as the user clicks. |

---

## 10. Phases

| Phase | Ships | Depends on |
|---|---|---|
| **0. Groundwork** | Vite + Preact skeleton served by the studio, tokens and fonts, the typed client from the Pydantic schemas, the fake host (gap 8), CSP (gap 9) | — |
| **1. Read-only monitor** | Top bar with host chips and Connect, rail and all-experiments (gap 1), stage strip (gap 2), Monitor with live chart, job chain and log, freshness states, Files, Approvals | gaps 1, 2 |
| **2. Edit and launch** | Config forms + YAML with the diff-and-save flow, the debounced check, Launch with the HPC plan, budgets and confirm, Resume, Cancel | gap 3 for a fast check |
| **3. Full lifecycle** | New experiment, Results (quick look, scorecard), Convert, the MCP Apps dashboard from the same components, notifications | gaps 4–7, 11 |

Phase 1 is useful on its own: it replaces `tail`, `qstat` and TensorBoard for a running chain.

**Status, 2026-11-04:** phases 0 and 1 are built (gaps 1 and 2 are derived in the browser for now). Phase 2 is
mostly built: Config editing (forms, YAML per section, the reviewed diff and save, re-applying after a conflict, the
debounced check with findings under fields, gen1 and run snapshots read-only), Resume, Cancel, and Launch with the
HPC plan and a confirmed Submit, including the typed confirmation for a plan over the per-plan budget.
Gaps 12–17 are closed; 16 and 17 are the bridge to Claude and its guides (§5.10).
Phase 3 is started: Results until `render` and `scores` exist, and New experiment from a template. See
[`README.md`](README.md).

---

## 11. Open questions

1. **The front-end stack:** *decided 2026-11-04: a prebuilt TypeScript SPA (§8).*
2. **The experiment boundary:** is "one `save_loc`" right when people reuse one `save_loc` for several configs, or
   one config for several `save_loc`s? (Trial S4 showed two runs sharing a `save_loc`.)
3. **A laptop-side static check:** install a torch-free slice of miles-credit in the studio's environment, so static
   checks are instant? This needs `credit.cli._check` importable without torch.
4. **Multiple users and shared experiments:** a project-level ledger, so collaborators see each other's runs
   (credit-mcp open question 4)? The GUI would show an owner column.
5. **JupyterHub:** the sketch's no-tunnel route. Does a login-node mode still matter for users who can't run a
   laptop studio? It would mean a `local` host running inside JupyterHub, sandboxed with bubblewrap.
6. **TensorBoard:** link out to it, or drop it? The live chart covers loss and lr; the event logs have more.
