# credit-mcp trial on Casper

Goal: run credit-mcp against real Casper before building the GUI. Stages 1–3 below go from read-only, to one tiny
job, to normal use. Record the findings at the bottom.

**Two modes, both worth trying.** Casper login nodes allow indefinite sessions, so both are realistic:

- **Laptop mode** (the design's main path): credit-mcp on the laptop reaches Casper over an SSH master opened once
  with 2FA.
- **Login-node mode:** Claude Code runs on a Casper login node, and credit-mcp uses `--local` there. There's no SSH
  hop and no latency question.

## 0. Setup

- **Log in once** in a terminal; this is where 2FA happens. The master lasts 8 h.
  `ssh -o ControlMaster=yes -o ControlPath=/tmp/credit-mcp-502/%C -o ControlPersist=8h -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -fN cdupuis@casper.hpc.ucar.edu`
- **Find the CREDIT conda env's python** on Casper: `conda env list`, or `~/.conda/envs/*/bin/python`.
- **Copy the `cmd/mcp-support` branch** to `/glade/work/cdupuis/credit-mcp-trial/miles-credit` with rsync over the
  master.
  - Stage 1 uses it through `PYTHONPATH`, so no env is modified.
  - Stage 2 needs it installed in an env that batch jobs activate. Decide which env then.
- **Register the host:**
  `credit-mcp add-host casper --ssh cdupuis@casper.hpc.ucar.edu --python <env python> --env PYTHONPATH=/glade/work/cdupuis/credit-mcp-trial/miles-credit --default`

## 1. Read-only (no allocation)

- **Connection:** `credit-mcp doctor`.
- **Timings:** a warm `ssh … true`, and a bare `python -P -c "import json, yaml"` started from the env.
- **Learn tools:**
  - `describe_system`
  - `list_components`
  - `check_config` on one of your real configs
- **An existing run:** `adopt` one of your runs (its `save_loc` and job ids), then look at `get_run`, `get_run_logs`
  and `get_run_metrics`. Old runs exercise the tqdm fallback.
- **Capture** `/opt/pbs/bin/qstat -x -f -F json <a few real job ids>`, plus the same in text form. These replace the
  unverified test samples (miles-credit `docs/source/remote-protocol.md`, "Scheduler queries").

## 2. One tiny job (a few GPU-minutes)

- **Plan a smoke config** on 1 GPU with a short walltime, then confirm it.
  - Watch `wait_for_run` and the progress metrics.
  - Check that the start confirmation appears in Claude Code.
- **Cancel test:** start a second job and cancel it. Expect `job.signaled` and `job.exited`, and state `cancelled`.
- **Walltime test:** give a third job a 5-minute walltime. Expect `job.signaled` TERM, the real exit code, and state
  `stopped`.
- **Cross-system test:** `queue@server` submission to Derecho from Casper (optional).

## 3. Normal use

- Run a multi-day chain while working normally.
- Leave the laptop off overnight; in the morning, one sync should catch up with no gaps.
- Try `credit-studio` and the SSE stream on the same cache.

## Findings

Stage 1 ran on 2026-10-30 (laptop mode → `crlogin2`, env `/glade/work/cdupuis/conda-envs/credit-casper`, branch at
`/glade/work/cdupuis/credit-mcp-trial/miles-credit` via `PYTHONPATH`).

| Item | Result |
|---|---|
| Warm SSH command latency | **0.55 s** over the master |
| Remote python start | **0.03 s** warm (0.64 s cold); light verbs end to end are **0.6–1.9 s** |
| Heavy verbs (torch import from GLADE) | **10–27 s** each (`check_config`, `list_components`, `describe_component`) |
| `.bashrc` noise handled by the sentinel | no problem seen |
| `qstat -F json` shape matches the parser | **yes**. Real output for 3 finished jobs parsed correctly, in both JSON and text form. Unknown ids → stderr + exit 153, known jobs still on stdout. |
| PBS log file names | **bug, fixed.** Casper writes `<jobid>.OU` (e.g. `6460503.casper-pbs.OU`) into the `-o` dir; the lookup only knew `*.o<n>`. Fixed in `credit/remote/_delta.py` with a test. |
| Adopting existing runs | works. Both of today's `ckpt_timing_*` runs show `completed` with the real exit codes and walltimes, and their CSV metrics read correctly. |
| `-k eod` log streaming / GLADE visibility delay | not yet measured (needs a running job) |
| TERM trap on a real walltime kill | stage 2 |
| Claude Code: elicitation confirm / 240 s wait | stage 2 |

**Smaller issues:**
- `crlogin*` hosts are classified as `system: ncar` rather than `casper`.
- `credit_version` reports the env's installed version, not the `PYTHONPATH` checkout.
- `diagnose_run` only judges the last job, so an earlier failed job in the same run (`6460503`, exit 1) isn't mentioned.
- Heavy verbs pay the torch import on every call. A per-session warm worker would fix that.

**Stage 2 setup:**
- **Branch install:** your checkout `~/workspaces/miles-credit` was switched to `cmd/mcp-support` (`aa0d6ab5`, plus the
  uncommitted `.OU` fix). The `credit-casper` env's editable install follows it.
- **Config:** `CREDIT_RUN_DIR/../mcp_trial_tiny/config.yml` is a copy of `ckpt_timing_10x`, edited through MCP: 1 GPU,
  10+3 batches per epoch, 2 epochs, 30 min walltime.
- **Two cosmetic bugs:**
  - `edit_config` keeps comments, but it reflows flow-style lists (`[ 'a', 'b' ]` → `['a', 'b']`, and multi-line lists
    become one line). The values are unchanged, but diffs get noisy.
  - The plan's text summary says "0 GPU-hours" for 0.5.

**Stage 2 tiny job (2026-10-31 00:35 UTC):** PBS `6461576.casper-pbs`, run `train-20261031T003403-1dd6`, 1 V100 on
`casper29`.

| Item | Result |
|---|---|
| Submit → queued → running | queued about 20 s; `job.started` marker at 00:35:08 |
| Time to first training batch | about 3 min (imports plus data loading), then about 1.5 min per epoch |
| Live events | `process.started`, then `train.progress` per batch with loss (window and epoch), lr warmup and grad_norm. Then `train.vars`, `train.epoch`, and `checkpoint.saved` for latest, ema, best, best_ema and backup, followed by `train.stopped: completed` and `job.exited 0`. |
| Write → visible on the laptop | **0.3–3 s** at best; worst case ≈ the 20 s polling interval of the trial script, so GLADE and SSH add very little |
| Final state | `completed · 2 epochs`. Both CSV rows and 12 progress points arrived; diagnose is clean. Walltime 4:58 of 30:00 (about 0.08 GPU-h). |
| Small bug | right after exit, the job view still showed the stale PBS state `running` (with exit 0). The run state was right (terminal markers override a stale scheduler; `remote-protocol.md`, "Run state"). The job view should apply the same marker override. |

**Stage 2 cancel and walltime tests (2026-10-31 00:44 UTC, 1 V100 each):**

| Test | Result |
|---|---|
| Cancel (`6461595`, `casper29`) | `cancel_run` ran at batch 9 of epoch 0 and `qdel`'d the job. Within one poll (≤ 17 s): `job.signaled TERM`, then `run.cancelled`, then `job.exited 1` (torchrun's own exit after a SignalException), and the run state became `cancelled`. Used 1:43 of walltime. |
| Walltime (`6461596`, `casper36`) | It trained 2 epochs with checkpoints, then PBS killed it at the 6:00 limit. The markers were `job.signaled TERM` then `job.exited 1`, written by the trap before the kill. The state became `stopped` ("walltime exceeded (TERM)"), and `diagnose_run` recommended lowering `trainer.num_epoch` or adding walltime, then `resume_run`. |
| Marker order, TERM trap | correct in both tests on real PBS |

**Small issues:**
- **Epoch numbering is mixed.** The detail text says "last checkpoint epoch 2" while the checkpoint's `epoch` field is 1. Text is 1-based and fields are 0-based; pick one convention, or label the text explicitly.
- **`diagnose_run` reports noise.** It lists torchrun's `SignalException` as an error even when a cancel or the walltime explains it; it should suppress that.
- **Stale job view.** The job view again showed PBS's stale `running` after exit (noted above).
- **`walltime_risk` unverified.** The follower only logged health on state changes, so it isn't confirmed whether `walltime_risk` was raised before the kill. Re-check it in stage 3.

**Before stage 2 (resolved above).** Batch jobs import `credit` from the env, whose editable install points at
`~/workspaces/miles-credit` (`bc078d7a`), not at the trial checkout. Without a change, jobs get the shell markers
but none of the `EventSink` events. The options are:
- check out `cmd/mcp-support` in that checkout
- install the branch into a separate env
- have scripts export `PYTHONPATH`

## S2: studio login to Casper (2026-11-03)

The first real login through CREDIT Studio's Connect dialog (`transport: inproc`), with `credit-studio --ssh-debug`.

| Item | Result |
|---|---|
| Host key | Casper presented `ssh-rsa`. It was confirmed in the dialog and saved to `$CREDIT_MCP_HOME/known_hosts`. Check it against `ssh-keygen -l -F casper.hpc.ucar.edu` (NCAR publishes no fingerprints that we found). |
| Auth methods offered | `publickey,keyboard-interactive`, after the UCAR authorized-use banner |
| Login | **blocked by maintenance** (all HPC resources down 2026-11-03, 6 am–6 pm MST, [arc.ucar.edu/articles/1070](https://arc.ucar.edu/articles/1070)). Each login node answered keyboard-interactive with one info-only round, `** This machine, crlogin1, is currently locked out to normal users. **`, then failed. `casper.hpc.ucar.edu` has 3 addresses (`.160`–`.162`); `crlogin1` (`.160`) is always first. Password and Duo not yet exercised. |
| **Bug, fixed:** opaque failure | The dialog said only "PermissionDenied". It now quotes the server's text when a node refuses before any prompt (shown with `textContent`). |
| **Bug, fixed:** one address only | The studio connected only to the first resolved address. It now tries each address of the host when a node refuses before any prompt, or doesn't answer. A failure after a prompt is final: answers are never replayed to another node. When every node refuses, the message says so. |
| **Bug, fixed:** token in the login URL | `credit-studio` printed `/login?t=<token>`, the long-lived bearer token, which then ended up in this chat. The URL now carries a one-time code (in memory, 10 min). `credit-mcp studio-link` mints another. Rotated the exposed token. |
| **Bug, fixed:** `doctor` in a read-only home | It crashed opening `owner.lock`; it now runs as a non-owner. (It still fails to write the cache in a read-only home, which only happens in a sandbox.) |
| Added | `credit-studio --ssh-debug`: asyncssh debug level 2 (no packet contents) plus the banner and each keyboard-interactive round (server text only). |
| **Login (2026-11-04)** | **works.** Password and Duo in the Connect dialog, after the outage ended. The session landed on `crlogin3`. |
| Claude's credit server through the studio | **works.** `connection_status`: `connected · in-process SSH session (cdupuis@casper.hpc.ucar.edu) (through CREDIT Studio)`, `remote.yaml` policy applied. `sync`: one round trip, no errors. Claude's shell still has no route to Casper (sandbox denies `*.hpc.ucar.edu`, even DNS), and no ControlMaster socket exists. |
| **Bug, fixed:** stale `as_of` on finished runs | `list_runs(max_age_s=0)` synced but reported each finished run `as_of` its last change (Oct 31). A finished run is now as current as the host's last good sync. |
| **Bug, fixed:** `list_runs` size | Five runs came to ~40k tokens: each carried its full `training_log.csv` row (a column per variable and metric). `list_runs` now keeps the headline columns; `get_run` and `get_run_metrics` keep them all. |
| Known, unchanged | Cached job views of the Oct 31 runs still show PBS's stale `R` (they predate the stage-2 fix and finished runs aren't re-fetched). `system` reports `ncar` for crlogin3 (should be `casper`). |

## S3: sandboxed studio on Casper (2026-11-04)

| Item | Result |
|---|---|
| Studio start | `credit-studio` restarted itself under Seatbelt; `sandbox_check(pid)` = 1 |
| Login | password and Duo in the Connect dialog, under the studio's profile |
| Claude's credit server through it | `connection_status`: connected (through CREDIT Studio); `sync`: no errors. (This session's own server was started before S3, so it isn't sandboxed yet; the next session's will be.) |
| Not yet exercised | a live `follow` stream from the sandboxed studio (no active runs); `serve` sandboxed under Claude Code |
| Pending on Casper | `system` still reports `ncar`: the `crlogin` → `casper` fix in miles-credit isn't synced there yet |

## S4: approvals and budgets on Casper (2026-11-04)

Casper on miles-credit `d7bdbd9c`. The studio and Claude's credit server are both new code and sandboxed (after a
`/mcp` reconnect: a fresh Claude session had kept the old, unsandboxed server process from the morning).

| Item | Result |
|---|---|
| `hello` | `system: casper` (the crlogin fix), and `policy.budgets` is present (none set; `used_gpu_hours_24h` 0). `connection_status` showed the pre-update `hello` until `describe_system` refreshed it. Fixed: a cached hello older than the current session is refetched. |
| Plan | `mcp_trial_tiny`, 1 V100, 10 min, 0.17 GPU-h; the options passed the new HPC validation |
| Start | `start_run` queued an approval in the studio and returned the submitted run about 2½ minutes after planning. The only way it returns one is through an approval, so this indicates the Approve click (not seen from the agent side). Job `6518262.casper-pbs`. |
| Queue | post-maintenance backlog: "Insufficient amount of resource", estimated start 2026-11-05 09:07 UTC. Not yet run. |
| **Bug, fixed:** stale epochs | The new run shows "2 of 2 epochs done" and the Oct 31 run's losses: a run in a `save_loc` that already has a `training_log.csv` picks up the old rows. Fixed in miles-credit: `create_run` records `csv_baseline` (rows and hashes of the existing file) and the delta starts after it; a rewritten file counts in full; `adopt` keeps the history. Runs created before the fix (incl. `6518262`) keep the old rows. |
| **Bug, fixed:** result size | `start_run`, `get_run` and `wait_for_run` still return the full per-variable `latest_epoch` (~20k tokens each); only `list_runs` was trimmed. Now every run result keeps the headline columns; `get_run_metrics` has the rest. |
| Not yet exercised | the over-budget typed confirmation, a rejection, cancel through an approval, and a finished run under the sandboxed studio |
