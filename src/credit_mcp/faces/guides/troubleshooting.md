# Troubleshooting CREDIT runs

Start with `diagnose_run(run_id)`: it reads the job's exit/signal markers, the traceback tail and the log, and
applies the rules below. Then confirm with `get_run_logs(run_id, grep=...)` before changing a config.

| Symptom | Likely cause | Fix |
|---|---|---|
| Log shows `DATA LOADING HANG DETECTED — first batch took >Ns` (preflight banner), or training sits at batch 0 | DataLoader workers × `prefetch_factor` × batch size × channels exhaust RAM, or slow storage | Lower `trainer.thread_workers` to 1 or 0 and `trainer.prefetch_factor` to 1. `trainer.dataloader_timeout_s` (default 300) sets the hang threshold. |
| Preflight RAM warning (estimate > 80 % of node memory) | Same as above, caught before the first batch | Same fixes, or request more memory (`--mem`, or more GPUs on Casper, where memory scales with `--gpus`). |
| CUDA out of memory in the preflight forward/backward pass or epoch 1 | Model or batch too large for the GPU | Lower `trainer.train_batch_size`, enable `trainer.activation_checkpoint`, use `trainer.amp`, or shard with `trainer.parallelism.data: fsdp2`. |
| `RendezvousConnectionError` / c10d errors | A torchrun rendezvous mismatch. PBS multi-node on Derecho launches with `mpiexec` (no c10d); single-node uses `torchrun --standalone`. Only SLURM multi-node uses `--rdzv-backend=c10d`. | Regenerate the script with `plan_run` rather than hand-editing it. For a single node pass `nodes: 1`. |
| Loss is NaN and the run stops | The gen2 trainer prunes on NaN loss (raises `optuna.TrialPruned`) unless `trainer.skip_nan_prune: True` | Lower `trainer.learning_rate`, set `trainer.grad_max_norm` (e.g. `dynamic`), check the scaler (`preblocks.per_step.*.scaler_path`) and data paths. |
| Loss > 100 or growing | Normalization wrong: missing or mismatched bridgescaler, wrong data paths | Run `check_config(path, deep=true)`; render a field with `plot_fields` and look for recognizable weather. Gen2 normalizes via a `bridgescaler_transform` preblock fitted by `credit preprocess`, not `mean_path`/`std_path`. |
| Loss flat (not decreasing) | LR too low or too high, scheduler misconfigured, warmup too long | Check `trainer.scheduler` (`scheduler_type`, `warmup_steps`, `total_steps`, `min_lr`); try a 10× lower LR. |
| `KeyError` for a registry key (e.g. `linear-warmup-cosine`, a model or loss type) | Old CREDIT install, or a typo | `check_config` names the bad key; on HPC reinstall with `pip install -e . --no-deps`. |
| Checkpoint not found on start | `trainer.load_weights: True` on a first run, or wrong `save_loc` | First runs use `load_weights: False` (the default). Resumes go through `resume_run`; at submit time the new run gets a `<run_dir>/config_reload.yml` with the reload flags set. |
| Job ended with signal TERM / exit 271 near the walltime | Walltime kill: `num_epoch` epochs don't fit in the walltime | Lower `trainer.num_epoch` (more, shorter chain jobs) or raise walltime; then `resume_run`. The `plan_run` walltime check warns about this. |
| Later chain jobs disappeared after one failed | Normal PBS `afterok` behaviour: a failed job cancels its dependents | Fix the cause, then `resume_run(run_id)` → `start_run(plan_id)`. |
| Run ended before `trainer.epochs` with `train.stopped` reason `early_stop` (state `completed`) | `trainer.stopping_patience` epochs without improving `trainer.training_metric` (default `valid_loss`) | Expected behaviour; the best weights are in `best_checkpoint.pt` / `best_checkpoint_ema.pt`. Raise the patience to train longer. |
| `credit rollout` ignores `-m` or `--ensemble-size` | Known CLI gap: only `-c`/`-p` are forwarded | Set the values in the config's `inference:` block instead. |
| Rollout with `--jobs N > 1` repeats work | Per-job init-time subsetting is not implemented | Use one job (`jobs: 1`). |

## Run states

A run's `state` is derived the same way by `credit status` and credit-mcp, in this order:
1. `cancelled`: someone cancelled it (a `run.cancelled` event exists).
2. `running`: some job is running.
3. `queued`: some job is queued or held (a job held on its `afterok` dependency counts as queued).
4. Otherwise, from the last job that actually started:
   - `completed`: it exited 0 and (for training) the trainer stopped with reason `completed` or `early_stop`;
   - `stopped`: it was killed by a signal (walltime, `qdel`: TERM), or training ended its `num_epoch` slice
     (`epochs_per_job`) with no later job pending. Resume it;
   - `failed`: non-zero exit, or the process wrote an `error` event. Diagnose before resuming;
   - `unknown`: anything else, including a run whose jobs never started.

`planned` is a plan that has not been started. A run whose `error.code` is `partial_submit` only got part of
its chain submitted: check the jobs, then cancel or resume.

Health flags on a run snapshot (`health`), derived at sync time; each has a matching `health_notes` entry:
- `stalled`: the process is alive (its `alive` heartbeat is fresh) but there has been no training progress for
  several typical step times. Usually a DataLoader hang or slow I/O; check the log for the preflight banner.
- `lost`: the scheduler says the job is running, but its `alive` heartbeat has gone silent. Only raised once the
  job wrote `process.started` (so a job still importing torch is never `lost`). Often a hung node or a killed
  process; `diagnose_run`, then consider `cancel_run` and `resume_run`.
- `walltime_risk`: the measured epoch time × the epochs left in this job exceeds the walltime left.
- `nan`, `diverging`: from the loss values.
