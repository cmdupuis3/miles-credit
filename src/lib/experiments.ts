// Experiments and lifecycle stages (DESIGN §4, §9 gaps 1 and 2): the studio groups runs by `save_loc`
// (`GET /api/experiments`, credit-mcp core/experiments.py) and says which need the person, in what order, and where each
// is in its lifecycle; Claude's list_experiments reads the same. This joins that list with the run and approval
// objects the GUI already holds and adds the presentation: labels, tones, where a run is, stage labels and commands.

import type { Approval, Experiment as ExperimentRow, RunSnapshot, RunState, StageKey, StageStatus }
  from '../api/types.gen';
import { parseTime } from './format';

export type Tone = 'run' | 'queue' | 'fail' | 'done' | 'todo';

export interface Experiment {
  /** `save_loc`, or `run:<run_id>` for a run that has none. */
  key: string;
  name: string;
  saveLoc: string | null;
  config: string | null;
  host: string;
  /** Newest first. */
  runs: RunSnapshot[];
  /** The run the experiment's state is about: a live one if any, else the newest. */
  focus: RunSnapshot;
  /** The newest train run, if any. */
  train: RunSnapshot | null;
  label: string;
  tone: Tone;
  where: string;
  attention: boolean;
  attentionWhy: string[];
  /** ms since epoch of the latest activity we know of. */
  updated: number;
  stale: boolean;
  approvals: Approval[];
  stages: Stage[];
  /** The experiment's config to edit (the studio's `editable_config`); `editablePath` gives a run's. */
  editableConfig: string | null;
  editableConfigIsSnapshot: boolean;
}

export function toneOf(state: RunState): Tone {
  switch (state) {
    case 'running':
      return 'run';
    case 'queued':
    case 'planned':
      return 'queue';
    case 'failed':
    case 'stopped':
      return 'fail';
    case 'completed':
      return 'done';
    default:
      return 'todo';
  }
}

const VERB: Record<string, Partial<Record<RunState, string>>> = {
  train: { running: 'Training', completed: 'Trained' },
  rollout: { running: 'Rolling out', completed: 'Rolled out' },
  preprocess: { running: 'Preprocessing', completed: 'Preprocessed' },
  realtime: { running: 'Forecasting', completed: 'Forecast done' },
};

const STATE_LABEL: Record<RunState, string> = {
  planned: 'Planned',
  queued: 'Queued',
  running: 'Running',
  completed: 'Completed',
  failed: 'Failed',
  cancelled: 'Cancelled',
  stopped: 'Stopped',
  unknown: 'Unknown',
};

/** "Training", "Queued", "Rolled out", "Stopped"... */
export function runLabel(r: Pick<RunSnapshot, 'kind' | 'state'>): string {
  return VERB[r.kind]?.[r.state] ?? STATE_LABEL[r.state] ?? r.state;
}

export function whereOf(r: RunSnapshot): string {
  const t = r.target ?? {};
  const cluster = typeof t.cluster === 'string' && t.cluster ? t.cluster : r.host;
  return cluster.charAt(0).toUpperCase() + cluster.slice(1);
}

// ---------------------------------------------------------------------------
// The lifecycle strip
// ---------------------------------------------------------------------------

export type { StageStatus };
/** The experiment's tabs follow its lifecycle: setup → training → testing → inference, plus its files. */
export type Tab = 'setup' | 'training' | 'testing' | 'inference' | 'files';

export const TABS: Tab[] = ['setup', 'training', 'testing', 'inference', 'files'];

/** Tab names from before the lifecycle tabs (links, Claude's older show_in_studio calls), mapped onto the new ones. */
const LEGACY_TAB: Record<string, Tab> = {
  monitor: 'training', config: 'setup', launch: 'training', results: 'inference',
};

/** A tab name from a URL or an event: a current one, a legacy one mapped, else null. */
export function tabNamed(name: unknown): Tab | null {
  if (typeof name !== 'string') return null;
  if ((TABS as string[]).includes(name)) return name as Tab;
  return LEGACY_TAB[name] ?? null;
}

/** The tab an experiment opens on: where it is in its lifecycle now. */
export function defaultTab(x: Pick<Experiment, 'focus' | 'train'>): Tab {
  const k = x.focus.kind;
  if (k === 'rollout' || k === 'realtime') return 'inference';
  if (k === 'preprocess' && !x.train) return 'setup';
  return 'training';
}

export interface Stage {
  key: StageKey;
  label: string;
  cmd: string;
  status: StageStatus;
  /** What the status was judged from, for the tooltip. */
  why: string;
  tab: Tab;
}

const STAGE: Record<StageKey, { label: string; cmd: string; tab: Tab }> = {
  configure: { label: 'Configure', cmd: 'credit begin', tab: 'setup' },
  check: { label: 'Check', cmd: 'credit check', tab: 'setup' },
  preprocess: { label: 'Preprocess', cmd: 'credit preprocess', tab: 'setup' },
  train: { label: 'Train', cmd: 'credit submit', tab: 'training' },
  rollout: { label: 'Roll out', cmd: 'credit rollout', tab: 'inference' },
  evaluate: { label: 'Evaluate', cmd: 'credit metrics', tab: 'testing' },
};

// ---------------------------------------------------------------------------

/** The studio's experiments (in its order) with their run and approval objects. A run the list doesn't have yet (one
 * just started, put in by `putRun`) joins the experiment at its save_loc until the list is reloaded; an experiment
 * none of whose runs are loaded is left out. */
export function joinExperiments(rows: ExperimentRow[], runs: RunSnapshot[], approvals: Approval[]): Experiment[] {
  const byId = new Map(runs.map((r) => [r.run_id, r]));
  const listed = new Set(rows.flatMap((x) => x.run_ids));
  const extra = new Map<string, RunSnapshot[]>();
  for (const r of runs) {
    if (listed.has(r.run_id)) continue;
    const key = r.save_loc || `run:${r.run_id}`;
    extra.set(key, [...(extra.get(key) ?? []), r]);
  }
  const out: Experiment[] = [];
  for (const x of rows) {
    const list = [...(extra.get(x.key) ?? []), ...x.run_ids.flatMap((id) => byId.get(id) ?? [])];
    const focus = byId.get(x.focus_run_id) ?? list[0];
    if (!focus) continue;
    out.push({
      key: x.key,
      name: x.name,
      saveLoc: x.save_loc,
      config: x.config,
      host: x.host,
      runs: list,
      focus,
      train: (x.train_run_id && byId.get(x.train_run_id)) || null,
      label: runLabel(focus),
      tone: toneOf(focus.state),
      where: whereOf(focus),
      attention: x.attention.length > 0,
      attentionWhy: x.attention,
      updated: parseTime(x.updated) ?? 0,
      stale: x.stale,
      approvals: approvals.filter((a) => x.approval_ids.includes(a.approval_id)),
      stages: x.stages.map((s) => ({ ...STAGE[s.key], key: s.key, status: s.status, why: s.why })),
      editableConfig: x.editable_config,
      editableConfigIsSnapshot: x.editable_config_is_snapshot,
    });
  }
  return out;
}

/** The experiment holding the run, else the one at the save_loc. */
export function findExperiment(list: Experiment[], runId: string | null | undefined,
  saveLoc: string | null | undefined): Experiment | null {
  if (runId) {
    const x = list.find((e) => e.runs.some((r) => r.run_id === runId));
    if (x) return x;
  }
  return saveLoc ? list.find((e) => e.saveLoc === saveLoc) ?? null : null;
}

/** The file to edit for `run`: its own config unless that is a run snapshot (under .credit/runs/), else the one the
 * studio found for the experiment. */
export function editablePath(x: Pick<Experiment, 'editableConfig' | 'editableConfigIsSnapshot'>, run: RunSnapshot):
  { path: string | null; snapshot: boolean } {
  if (run.config && !run.config.includes('/.credit/runs/')) return { path: run.config, snapshot: false };
  if (x.editableConfigIsSnapshot && run.config) return { path: run.config, snapshot: true };
  return { path: x.editableConfig, snapshot: x.editableConfigIsSnapshot };
}
