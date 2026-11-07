# Gen1 vs gen2 configs

CREDIT has two generations of the data/training pipeline. Prefer gen2 for new work; gen1 is kept for
reference and reproducibility (`config/gen_1/`).

| | gen1 (legacy) | gen2 (current) |
|---|---|---|
| `trainer.type` | `era5`, `era5-gen1`, `era5-ensemble`, `ensemble-gen1` | `gen2` (alias `era5-gen2`) |
| Data schema | flat `data:` block | nested `data.source.<name>` with typed channels: `prognostic`, `diagnostic`, `dynamic_forcing`, `static`, each with `vars_3D`/`vars_2D` and a `path` |
| Validation data | `data_valid` | `validation_data` (legacy name `data_valid` still read) |
| `forecast_len` | `0` = one step | `1` = one step (1-indexed) |
| Normalization | `mean_path` / `std_path` | a `bridgescaler_transform` preblock (`preblocks.per_step.<name>.scaler_path`), fitted by `credit preprocess` |
| Parallelism | `trainer.mode: none|ddp|fsdp` | `trainer.parallelism: {data: none|ddp|fsdp2, tensor: N, domain: N}` (a leftover `trainer.mode` is ignored) |
| Rollout block | `predict:` | `inference:` (`run_mode: batch|single`, `batch_forecast`, `single_forecast`, `output`, `save_forecast`) |
| Pre/post-processing | conservation fixers called directly | explicit `preblocks` (must end with `concat`) and `postblocks` (must start with `reconstruct`) |

Note: `credit realtime` still reads the `predict:` block; `credit rollout` and `--mode rollout` read
`inference:`.

## Migrating
`credit convert -c old.yml [-o new.yml] [-y]` converts a gen1 config:
- sets `trainer.type` to the gen2 trainer and nests the data block under `data.source`;
- adds 1 to `forecast_len` and `valid_forecast_len`;
- maps `trainer.mode` to `trainer.parallelism` (`fsdp` → `fsdp2`; FSDP1 checkpoints cannot be resumed);
- asks about EMA, TensorBoard, ensembles and PBS settings (`-y` takes defaults);
- writes `<input>_gen2.yml` unless `-o` is given.

Then run `check_config` on the result: `credit check` skips gen1 configs, so a clean check is only meaningful
after conversion. The `migrate-gen1` prompt walks through this with credit-mcp tools.
