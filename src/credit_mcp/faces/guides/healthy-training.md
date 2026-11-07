# What healthy training looks like

Read the curves with `get_run_metrics(run_id)` (one row per epoch from `training_log.csv`) or
`get_run_metrics(run_id, source="progress")` (intra-epoch loss, LR and gradient norm, bucketed in time).

- **Epoch 1:** `train_loss` is order 1 (roughly 1–3) for a normalized gen2 setup. Values above ~100 almost
  always mean a normalization or data-path problem.
- **Trend:** loss falls steadily epoch over epoch; the fall slows but should not reverse.
- **Validation:** `valid_loss` tracks `train_loss`. A widening gap with rising `valid_loss` is overfitting;
  early stopping (`trainer.stopping_patience`, metric `trainer.training_metric`) will end the run.
- **Learning rate:** follows the scheduler (`linear-warmup-cosine`: rises over `warmup_steps`, then decays to
  `min_lr`). A flat curve during warmup is normal.
- **Gradient norm:** stable or slowly falling. Spikes that grow are an early sign of divergence; consider
  `trainer.grad_max_norm` (a number, or `dynamic`).
- **Throughput:** `samples_per_s` should be steady. A sudden drop usually means I/O contention or a
  DataLoader problem.
- **Pictures:** after ~10 epochs `plot_fields(run_id, ["VAR_2T"])` (or `credit plot -c config.yml
  --field VAR_2T --denorm`) should show recognizable weather patterns.

Columns in `training_log.csv`: `epoch`, `train_loss`, `valid_loss`, `train_`/`valid_` × `rmse`, `r2score`,
`bias`, `acc`, `mae`, `lr`, plus per-variable columns (`train_loss_var/<var>`, …) when
`trainer.save_metric_vars` is on.

Health flags on a snapshot (`nan`, `diverging`, `stalled`, `walltime_risk`, `lost`) are computed from the same
signals; treat any flag other than `ok` as a reason to look closer.
