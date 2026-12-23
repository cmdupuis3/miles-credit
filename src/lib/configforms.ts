// Forms for the common keys of a config's sections (DESIGN §5.6: "common things as forms, everything else as YAML").
// No schema is invented: a field shows only when its key is in the file, unless it's marked `always` (then setting it
// adds the key). Everything else stays editable as YAML. Labels and help follow the sketch.

import type { Path } from './yamlops';

export type FieldKind = 'int' | 'float' | 'text' | 'bool' | 'select';

export interface FieldSpec {
  path: Path;
  label: string;
  kind: FieldKind;
  help?: string;
  options?: string[];
  /** Offer the field even when the key isn't in the file. */
  always?: boolean;
  wide?: boolean;
  min?: number;
}

export interface FieldGroup {
  title?: string;
  fields: FieldSpec[];
}

export interface SectionForm {
  title: string;
  note?: string;
  groups: FieldGroup[];
}

const f = (path: string, label: string, kind: FieldKind, extra: Partial<FieldSpec> = {}): FieldSpec =>
  ({ path: path.split('.'), label, kind, ...extra });

export const FORMS: Record<string, SectionForm> = {
  save_loc: {
    title: 'Where outputs go',
    note: 'Checkpoints, training_log.csv, logs and the run records all land here.',
    groups: [{ fields: [f('save_loc', 'save_loc', 'text', { wide: true, help: 'Must be inside your folders on the host.' })] }],
  },
  seed: { title: 'Random seed', groups: [{ fields: [f('seed', 'Seed', 'int')] }] },
  trainer: {
    title: 'Trainer and optimization',
    note: 'Common settings as a form. Everything else stays editable in the YAML.',
    groups: [
      {
        title: 'Schedule',
        fields: [
          f('trainer.epochs', 'Total epochs', 'int', { help: 'Across all chained jobs.', min: 1, always: true }),
          f('trainer.num_epoch', 'Epochs per job', 'int',
            { help: 'credit submit chains ⌈epochs ÷ num_epoch⌉ jobs; one job must fit in the walltime.', min: 1,
              always: true }),
          f('trainer.train_batch_size', 'Batch size per GPU', 'int', { min: 1 }),
          f('trainer.valid_batch_size', 'Validation batch size', 'int', { min: 1 }),
          f('trainer.batches_per_epoch', 'Batches per epoch', 'int', { help: '0 = the full dataset.', min: 0 }),
          f('trainer.valid_batches_per_epoch', 'Validation batches per epoch', 'int', { min: 0 }),
          f('trainer.stopping_patience', 'Early-stopping patience', 'int', { min: 0 }),
        ],
      },
      {
        title: 'Optimizer',
        fields: [
          f('trainer.learning_rate', 'Learning rate', 'float'),
          f('trainer.weight_decay', 'Weight decay', 'float'),
          f('trainer.grad_max_norm', 'Gradient clipping (max norm)', 'float',
            { help: 'Also turns on grad_norm in the live progress.' }),
          f('trainer.use_scheduler', 'Use a learning-rate scheduler', 'bool'),
          f('trainer.scheduler.scheduler_type', 'Scheduler', 'select',
            { options: ['linear-warmup-cosine', 'cosine-annealing', 'cosine-annealing-restarts', 'plateau', 'lambda'] }),
          f('trainer.use_ema', 'Keep an EMA of the weights', 'bool'),
        ],
      },
      {
        title: 'Parallelism and memory',
        fields: [
          f('trainer.parallelism.data', 'Data parallelism', 'select', { options: ['none', 'ddp', 'fsdp2'] }),
          f('trainer.mode', 'Mode (gen1)', 'select',
            { options: ['none', 'ddp', 'fsdp'], help: 'gen2 reads trainer.parallelism and ignores this.' }),
          f('trainer.thread_workers', 'DataLoader workers', 'int', { min: 0 }),
          f('trainer.amp', 'Mixed precision', 'bool'),
          f('trainer.activation_checkpoint', 'Activation checkpointing', 'bool'),
        ],
      },
      {
        title: 'Checkpoints',
        fields: [
          f('trainer.save_metric_vars', 'Per-variable metrics in training_log.csv', 'bool'),
          f('trainer.save_best_weights', 'Keep the best weights', 'bool'),
          f('trainer.load_weights', 'Start from saved weights', 'bool'),
          f('trainer.reload_epoch', 'Continue the epoch count', 'bool'),
        ],
      },
    ],
  },
  data: {
    title: 'Training data',
    groups: [{
      fields: [
        f('data.start_datetime', 'Start', 'text'),
        f('data.end_datetime', 'End', 'text'),
        f('data.timestep', 'Timestep', 'text'),
        f('data.history_len', 'History length (steps)', 'int', { min: 0 }),
        f('data.forecast_len', 'Forecast length (steps)', 'int', { help: 'gen2 is 1-indexed: 1 = single step.', min: 0 }),
        f('data.scaler_type', 'Scaler type', 'text'),
        f('data.mean_path', 'Mean file', 'text', { wide: true }),
        f('data.std_path', 'Std file', 'text', { wide: true }),
      ],
    }],
  },
  validation_data: {
    title: 'Validation data',
    groups: [{
      fields: [
        f('validation_data.start_datetime', 'Start', 'text'),
        f('validation_data.end_datetime', 'End', 'text'),
        f('validation_data.forecast_len', 'Forecast length (steps)', 'int', { min: 0 }),
      ],
    }],
  },
  model: {
    title: 'Model',
    note: 'The model class is chosen by type; its arguments are the rest of the block.',
    groups: [{
      fields: [
        f('model.type', 'Type', 'text', { help: 'See `credit components models`.' }),
        f('model.frames', 'Frames', 'int', { min: 1 }),
        f('model.image_height', 'Image height', 'int', { min: 1 }),
        f('model.image_width', 'Image width', 'int', { min: 1 }),
        f('model.dropout', 'Dropout', 'float'),
      ],
    }],
  },
  loss: {
    title: 'Loss',
    groups: [{
      fields: [
        f('loss.training_loss', 'Training loss', 'text'),
        f('loss.use_latitude_weighting', 'Latitude weighting', 'bool'),
        f('loss.use_variable_weights', 'Variable weights', 'bool'),
      ],
    }],
  },
  inference: {
    title: 'Rollout',
    groups: [{
      fields: [
        f('inference.run_mode', 'Run mode', 'select', { options: ['batch', 'single'] }),
        f('inference.save_forecast', 'Save forecasts to', 'text', { wide: true }),
      ],
    }],
  },
  pbs: {
    title: 'Batch submission settings',
    note: 'Defaults for launching. The launch dialog’s fields and CLI flags still override them.',
    groups: [{
      fields: [
        f('pbs.project', 'Account', 'text'),
        f('pbs.queue', 'Queue', 'text'),
        f('pbs.walltime', 'Walltime', 'text', { help: 'HH:MM:SS' }),
        f('pbs.nodes', 'Nodes', 'int', { min: 1 }),
        f('pbs.ngpus', 'GPUs per node', 'int', { min: 1 }),
        f('pbs.ncpus', 'CPUs per node', 'int', { min: 1 }),
        f('pbs.mem', 'Memory', 'text'),
        f('pbs.gpu_type', 'GPU type', 'text'),
        f('pbs.conda', 'Conda environment', 'text', { wide: true }),
        f('pbs.job_name', 'Job name', 'text'),
      ],
    }],
  },
};

/** What a form input becomes, or an error for the person. Empty optional text means "leave it". */
export function parseInput(kind: FieldKind, raw: string): { value: unknown } | { error: string } {
  const s = raw.trim();
  if (kind === 'int') {
    if (!/^-?\d+$/.test(s)) return { error: 'A whole number' };
    return { value: Number(s) };
  }
  if (kind === 'float') {
    const n = Number(s);
    if (s === '' || !Number.isFinite(n)) return { error: 'A number, like 0.001 or 1e-4' };
    return { value: n };
  }
  return { value: raw };
}

export function displayValue(v: unknown): string {
  if (v === null || v === undefined) return '';
  if (typeof v === 'number') return String(v);
  if (typeof v === 'string') return v;
  return JSON.stringify(v);
}
