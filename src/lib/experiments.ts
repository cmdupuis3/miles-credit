// Experiments and lifecycle stages, derived in the browser from the run list (DESIGN §4, §9 gaps 1 and 2).
//
// The API has runs, not experiments. Until the studio grows `GET /api/experiments`, an experiment is the set of runs
// that share a `save_loc`. Configs with no run yet, and stages that need file probes (the scaler file, scores), can't be
// seen from here; the stage notes say what each one was judged from.

import type { Approval } from '../api/extra';
import type { RunSnapshot, RunState } from '../api/types.gen';
import { basename, parseTime } from './format';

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
}

const LIVE: RunState[] = ['running', 'queued', 'planned'];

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

/** The latest moment we know something happened in this run. */
export function activityOf(r: RunSnapshot): number {
  const ts = [r.created, r.progress?.updated_at, r.last_checkpoint?.at,
    ...r.jobs.flatMap((j) => [j.started_at, j.ended_at])];
  let best = 0;
  for (const t of ts) {
    const v = parseTime(t ?? null);
    if (v !== null && v > best) best = v;
  }
  return best || parseTime(r.as_of) || 0;
}

/** Which approvals concern this run (start_run of a plan into its save_loc, cancel_run of it, resumes of it). */
export function approvalTouches(a: Approval, runs: RunSnapshot[], saveLoc: string | null): boolean {
  const ids = new Set(runs.map((r) => r.run_id));
  if (typeof a.args.run_id === 'string' && ids.has(a.args.run_id)) return true;
  if (typeof a.summary.run_id === 'string' && ids.has(a.summary.run_id)) return true;
  const plan = a.summary.plan;
  if (plan) {
    if (plan.parent_run_id && ids.has(plan.parent_run_id)) return true;
    if (saveLoc && plan.save_loc === saveLoc) return true;
  }
  const path = typeof a.args.path === 'string' ? a.args.path : null;
  if (path && (runs.some((r) => r.config === path) || (saveLoc && path.startsWith(saveLoc + '/')))) return true;
  return false;
}

export function groupExperiments(runs: RunSnapshot[], approvals: Approval[] = []): Experiment[] {
  const groups = new Map<string, RunSnapshot[]>();
  for (const r of runs) {
    const key = r.save_loc || `run:${r.run_id}`;
    const g = groups.get(key);
    if (g) g.push(r);
    else groups.set(key, [r]);
  }
  const pending = approvals.filter((a) => a.state === 'pending' || a.state === 'running');
  const out: Experiment[] = [];
  for (const [key, list] of groups) {
    const sorted = [...list].sort((a, b) => (parseTime(b.created) ?? 0) - (parseTime(a.created) ?? 0));
    const newest = sorted[0]!;
    const focus = sorted.find((r) => LIVE.includes(r.state)) ?? newest;
    const train = sorted.find((r) => r.kind === 'train') ?? null;
    const saveLoc = newest.save_loc;
    const mine = pending.filter((a) => approvalTouches(a, sorted, saveLoc));
    const why: string[] = [];
    if (focus.state === 'failed') why.push('failed');
    if (focus.state === 'stopped') why.push('stopped');
    for (const r of sorted.filter((x) => LIVE.includes(x.state))) {
      for (const h of r.health) if (h !== 'ok') why.push(h.replace('_', ' '));
    }
    if (mine.length) why.push(mine.length === 1 ? 'approval waiting' : `${mine.length} approvals waiting`);
    out.push({
      key,
      name: saveLoc ? basename(saveLoc) : newest.name,
      saveLoc,
      config: train?.config ?? newest.config ?? null,
      host: focus.host,
      runs: sorted,
      focus,
      train,
      label: runLabel(focus),
      tone: toneOf(focus.state),
      where: whereOf(focus),
      attention: why.length > 0,
      attentionWhy: why,
      updated: Math.max(...sorted.map(activityOf)),
      stale: sorted.some((r) => r.stale),
      approvals: mine,
    });
  }
  return sortExperiments(out);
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

/** Needs-you first (failed, stopped, a health flag, an approval), then running, then the rest by last update. */
export function sortExperiments(list: Experiment[]): Experiment[] {
  const rank = (x: Experiment) => (x.attention ? 0 : LIVE.includes(x.focus.state) ? 1 : 2);
  return [...list].sort((a, b) => rank(a) - rank(b) || b.updated - a.updated || a.name.localeCompare(b.name));
}

// ---------------------------------------------------------------------------
// The lifecycle strip
// ---------------------------------------------------------------------------

export type StageStatus = 'done' | 'active' | 'wait' | 'fail' | 'next' | 'todo';
export type Tab = 'monitor' | 'config' | 'launch' | 'results' | 'files';

export interface Stage {
  key: 'configure' | 'check' | 'preprocess' | 'train' | 'rollout' | 'evaluate';
  label: string;
  cmd: string;
  status: StageStatus;
  /** What the status was judged from, for the tooltip. */
  why: string;
  tab: Tab;
}

function newest(runs: RunSnapshot[], kind: string): RunSnapshot | null {
  return runs.find((r) => r.kind === kind) ?? null;
}

function statusOfRun(r: RunSnapshot): StageStatus {
  switch (r.state) {
    case 'completed':
      return 'done';
    case 'running':
      return 'active';
    case 'queued':
    case 'planned':
      return 'wait';
    case 'failed':
    case 'stopped':
    case 'cancelled':
      return 'fail';
    default:
      return 'todo';
  }
}

export function stages(x: Pick<Experiment, 'runs' | 'config'>): Stage[] {
  const runs = x.runs;
  const anyStarted = (kind: string) =>
    runs.some((r) => r.kind === kind && r.jobs.some((j) => j.started_at || j.state === 'running' || j.exec_host));
  const doneKind = (kind: string) => runs.some((r) => r.kind === kind && r.state === 'completed');
  const trained = anyStarted('train') || doneKind('train');

  const out: Stage[] = [];
  out.push({ key: 'configure', label: 'Configure', cmd: 'credit begin', tab: 'config',
    status: x.config ? 'done' : 'todo', why: x.config ? `config: ${x.config}` : 'no config recorded on any run' });

  out.push({ key: 'check', label: 'Check', cmd: 'credit check', tab: 'config',
    status: trained ? 'done' : 'todo',
    why: trained ? 'a training job started with this config' : 'not checked from here yet' });

  const pre = newest(runs, 'preprocess');
  let preStatus: StageStatus = 'todo';
  let preWhy = 'no preprocess run, and no training has started';
  if (pre && pre.state !== 'completed' && !trained) {
    preStatus = statusOfRun(pre);
    preWhy = `preprocess run ${pre.run_id} is ${pre.state}`;
  } else if (doneKind('preprocess')) {
    preStatus = 'done';
    preWhy = 'a preprocess run completed';
  } else if (trained) {
    preStatus = 'done';
    preWhy = 'training started, so the scaler file was there';
  }
  out.push({ key: 'preprocess', label: 'Preprocess', cmd: 'credit preprocess', tab: 'launch', status: preStatus,
    why: preWhy });

  const train = newest(runs, 'train');
  let trainStatus: StageStatus = 'todo';
  let trainWhy = 'no train run yet';
  if (train) {
    trainStatus = doneKind('train') && train.state !== 'running' && train.state !== 'queued' ? 'done'
      : statusOfRun(train);
    trainWhy = `train run ${train.run_id} is ${train.state}`;
  }
  out.push({ key: 'train', label: 'Train', cmd: 'credit submit', tab: 'monitor', status: trainStatus, why: trainWhy });

  const roll = newest(runs, 'rollout');
  out.push({ key: 'rollout', label: 'Roll out', cmd: 'credit rollout', tab: 'results',
    status: roll ? statusOfRun(roll) : 'todo', why: roll ? `rollout run ${roll.run_id} is ${roll.state}` :
      'no rollout run yet' });

  out.push({ key: 'evaluate', label: 'Evaluate', cmd: 'credit metrics', tab: 'results', status: 'todo',
    why: 'scores are not available from the studio yet' });

  // The first not-yet stage after the last finished one is where the experiment is: mark it "next".
  let lastDone = -1;
  out.forEach((s, i) => {
    if (s.status !== 'todo') lastDone = i;
  });
  const nxt = out.findIndex((s, i) => i > lastDone && s.status === 'todo');
  const prev = out[lastDone];
  if (nxt >= 0 && (lastDone < 0 || prev?.status === 'done')) out[nxt]!.status = 'next';
  return out;
}

// ---------------------------------------------------------------------------

/** The file to edit: the experiment's own config, not the snapshot a run was submitted with. */
export function editablePath(x: Pick<Experiment, 'config' | 'runs'>, run: RunSnapshot): { path: string | null; snapshot: boolean } {
  const cands = [run.config, x.config, ...x.runs.map((r) => r.config)].filter((p): p is string => Boolean(p));
  const own = cands.find((p) => !p.includes('/.credit/runs/'));
  return own ? { path: own, snapshot: false } : { path: cands[0] ?? null, snapshot: cands.length > 0 };
}
