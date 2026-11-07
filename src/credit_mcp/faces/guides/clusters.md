# Clusters and schedulers

`credit-mcp` talks to each HPC host over one SSH ControlMaster connection (one 2FA approval per working
session). If a tool returns `needs_login`, the user must run the `login_command` it gives in a terminal;
the MCP server never handles credentials.

## Casper (NCAR, PBS)
- Single node. Jobs launch with `torchrun --standalone`.
- Queue `casper`. GPU type unset by default (any of V100/A100/H100); pick one with `gpu_type`.
- Memory scales with the number of GPUs requested.

## Derecho (NCAR, PBS)
- Queue `main`, GPUs `a100_80gb` (4 per node).
- Single node: `torchrun --standalone`.
- Multi-node: `mpiexec -n nodes*gpus --ppn gpus python <app>` with `MASTER_ADDR`/`MASTER_PORT` set
  (no torchrun, no c10d). `launcher: pbsdsh` is the alternative.
- With `queue@server` (`main@desched1`, `casper@casper-pbs`) one login host can submit to both machines.

## Perlmutter (NERSC, SLURM)
- `scheduler: slurm`. Multi-node uses `torchrun --rdzv-backend=c10d`. `queue` is the partition; `constraint`
  and `qos` are SLURM-only options.

## Common to all
- Account resolution: the `account` option → config `pbs.project`/`pbs.account` → `$PBS_ACCOUNT` → `NAML0001`.
- `credit submit` needs the config's `pbs:` block to name a conda env (`pbs.conda`, e.g. `credit-casper` or
  `credit-derecho`). `plan_run` also works without a `pbs:`/`slurm:` block when `options` supplies what's missing
  (`conda_env`, `account`, …); otherwise it returns a `config_error` naming the gap.
- NCAR data root: `/glade/campaign/cisl/aiml/ksha/CREDIT_data/`; fitted scalers live under
  `/glade/campaign/cisl/aiml/credit/credit_scalers/`.
- Suggested `save_loc`: `/glade/derecho/scratch/$USER/CREDIT_runs/<name>`.
- Casper's `qstat` on `PATH` is a caching wrapper that can be minutes behind; credit-mcp uses
  `/opt/pbs/bin/qstat`.

`describe_system(host)` reports what the host actually has (schedulers, CREDIT version, allowed paths).
`plan_run` resolves all of the above into the exact batch scripts before anything is submitted.
