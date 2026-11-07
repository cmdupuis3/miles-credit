# Chained training jobs

A long training run is split into a chain of batch jobs because each job is limited by walltime.

- `trainer.epochs` is the total target; `trainer.num_epoch` is how many epochs each job trains.
- Chain length = `ceil(epochs / num_epoch)`. Example: 100 epochs at 10 per job = 10 jobs.
- Job 1 starts fresh (or from a checkpoint when resuming) and runs the run's config snapshot,
  `<run_dir>/config.yml`. Jobs 2..N depend on the previous job with `afterok` and run
  `<run_dir>/config_reload.yml`, written at submit time, which sets `load_weights`, `load_optimizer`,
  `load_scaler`, `load_scheduler` and `reload_epoch` to true. (Older CREDIT versions wrote
  `<save_loc>/config_reload.yml` instead.)
- If a job fails, PBS cancels the remaining `afterok` jobs. Nothing is lost: checkpoints stay in `save_loc`.
- Pick `num_epoch` so one job's epochs fit comfortably in the walltime (measured epoch time × `num_epoch`
  plus startup, with ~15 % margin). `plan_run` warns when they don't.

With credit-mcp:
1. `plan_run(kind="train", config=...)` shows the chain: one script per job, dependencies, GPU-hours.
2. `start_run(plan_id)` submits it (this spends allocation; ask the user first).
3. After a failure or a `stopped` run: `resume_run(run_id)` returns a plan for a *new* run (its
   `parent_run_id` is the old one) that reloads the last checkpoint from the parent's config snapshot. Its chain
   defaults to `ceil((epochs_total − last logged epoch) / epochs_per_job)`, at least 1. Start it with
   `start_run` only after the user agrees.

CLI equivalent: `credit submit --cluster derecho -c config.yml --gpus 4 --chain 10` and
`credit submit ... --reload --chain N`.
