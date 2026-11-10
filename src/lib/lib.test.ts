import { describe, expect, it } from 'vitest';
import type { Approval, PlanBudget, RunSnapshot } from '../api/types.gen';
import { budgetLine, confirmAmount, isPerPlanRefusal } from './budget';
import { editablePath, groupExperiments, runLabel, stages, toneOf } from './experiments';
import { ago, duration, sig, shq, toNum, utcTime } from './format';
import { admitAppend, dropOverlap, splitUnfinished } from './logs';
import { lossTail, mergeRows, parseVarColumn, perVarColumns, rowsOf, validTwins } from './metrics';
import { href, parseHash } from './router';

function run(p: Partial<RunSnapshot>): RunSnapshot {
  return {
    run_id: 'train-1', host: 'casper', name: 'exp', kind: 'train', state: 'running', detail: '', health: ['ok'],
    health_notes: [], created: '2026-11-04T10:00:00Z', created_by: 'cli', config: '/s/exp/config.yml',
    save_loc: '/s/exp', run_dir: '/s/exp/.credit/runs/train-1', target: { cluster: 'casper' }, epochs_total: 10,
    epochs_per_job: 5, epochs_left: null, chain_left: null, jobs: [], progress: null, latest_epoch: null, epoch_tail: null, best: null,
    last_checkpoint: null,
    stop_reason: null, error: null, parent_run_id: null, as_of: '2026-11-04T12:00:00Z', stale: false, cli: null,
    cli_actions: { resume: null, cancel: null, cancel_pending: null, rollout: null },
    ...p,
  };
}

const started = [{ index: 1, job_id: '1.pbs', job_key: '1', state: 'running' as const, raw_state: 'R',
  exit_status: null, signal: null, exec_host: 'c1', estimated_start: null, started_at: '2026-11-04T10:05:00Z',
  ended_at: null, walltime_used: '01:00:00', walltime_limit: '12:00:00', walltime_used_s: 3600,
  walltime_limit_s: 43200, comment: null, end_cause: null, walltime_exceeded: false }];

describe('format', () => {
  it('reads API floats, including NaN sent as a string', () => {
    expect(toNum(1.5)).toBe(1.5);
    expect(Number.isNaN(toNum('NaN'))).toBe(true);
    expect(toNum('Infinity')).toBe(Infinity);
    expect(toNum('')).toBeNull();
    expect(toNum('0.25')).toBe(0.25);
    expect(toNum({})).toBeNull();
  });
  it('shows three significant digits', () => {
    expect(sig(0.45312)).toBe('0.453');
    expect(sig(1.6)).toBe('1.60');
    expect(sig(24.43)).toBe('24.4');
    expect(sig('NaN')).toBe('NaN');
    expect(sig(null)).toBe('—');
    expect(sig(12345)).toBe('12,345');
  });
  it('formats durations and ages', () => {
    expect(duration(5)).toBe('5 s');
    expect(duration(240)).toBe('4 min');
    expect(duration(6720)).toBe('1 h 52 min');
    expect(duration(4.7 * 86400)).toBe('4.7 days');
    expect(ago(Date.now() - 12_000)).toBe('12 s ago');
  });
  it('shows UTC times with the date when not today', () => {
    const now = Date.parse('2026-11-04T09:00:00Z');
    expect(utcTime('2026-11-04T09:07:00Z', now)).toBe('09:07 UTC');
    expect(utcTime('2026-11-05T01:00:00Z', now)).toBe('11-05 01:00 UTC');
  });
  it('quotes shell words only when needed', () => {
    expect(shq('/glade/u/config.yml')).toBe('/glade/u/config.yml');
    expect(shq("it's here")).toBe("'it'\\''s here'");
  });
});

describe('metrics', () => {
  it('parses per-variable columns', () => {
    expect(parseVarColumn('valid_rmse/ERA5/prognostic/3d/temperature')).toMatchObject({
      split: 'valid', metric: 'rmse', source: 'ERA5', group: 'prognostic', dim: '3d', name: 'temperature' });
    expect(parseVarColumn('valid_loss')).toBeNull();
  });
  it('prefers validation rmse columns', () => {
    const cols = ['epoch', 'train_rmse/ERA5/prognostic/3d/t', 'valid_rmse/ERA5/prognostic/3d/t',
      'valid_acc/ERA5/prognostic/3d/t'];
    expect(perVarColumns(cols).map((c) => c.column)).toEqual(['valid_rmse/ERA5/prognostic/3d/t']);
    expect(perVarColumns(['train_mae/ERA5/x/2d/sp']).map((c) => c.metric)).toEqual(['mae']);
    expect(validTwins(['train_rmse/a/b'])).toEqual(['valid_rmse/a/b']);
  });
  it('merges epoch rows by epoch', () => {
    const rows = rowsOf({ columns: ['epoch', 'train_loss'], rows: [[0, 1.0], [1, 0.8]] });
    const merged = mergeRows(rows, [{ epoch: 1, valid_loss: 0.9 }, { epoch: 2, train_loss: 0.7 }]);
    expect(merged).toEqual([{ epoch: 0, train_loss: 1.0 }, { epoch: 1, train_loss: 0.8, valid_loss: 0.9 },
      { epoch: 2, train_loss: 0.7 }]);
  });
});

describe('experiments', () => {
  it('groups runs by save_loc and picks the live run as focus', () => {
    const xs = groupExperiments([
      run({ run_id: 'train-old', state: 'stopped', created: '2026-11-01T00:00:00Z' }),
      run({ run_id: 'train-new', state: 'running', created: '2026-11-03T00:00:00Z', jobs: started }),
      run({ run_id: 'roll', kind: 'rollout', state: 'completed', save_loc: '/s/other', created: '2026-11-02T00:00:00Z' }),
    ]);
    expect(xs.map((x) => x.name)).toEqual(['exp', 'other']);
    expect(xs[0]!.focus.run_id).toBe('train-new');
    expect(xs[0]!.label).toBe('Training');
    expect(xs[1]!.label).toBe('Rolled out');
  });
  it('sorts experiments that need the user first', () => {
    const xs = groupExperiments([
      run({ run_id: 'a', save_loc: '/s/a', state: 'running' }),
      run({ run_id: 'b', save_loc: '/s/b', state: 'completed' }),
      run({ run_id: 'c', save_loc: '/s/c', state: 'failed' }),
      run({ run_id: 'd', save_loc: '/s/d', state: 'running', health: ['stalled'] }),
    ]);
    expect(xs.map((x) => x.key)).toEqual(['/s/c', '/s/d', '/s/a', '/s/b']);
    expect(xs[1]!.attentionWhy).toEqual(['stalled']);
  });
  it('ties a pending approval to its experiment', () => {
    const appr = { approval_id: 'appr-1', action: 'cancel_run', host: 'casper', args: { run_id: 'b' },
      summary: { title: 'Cancel run b' }, state: 'pending', requested_by: 'claude', created_at: 0, expires_at: 0,
      decided_at: null, decided_by: null, result: null, error: null } as Approval;
    const xs = groupExperiments([run({ run_id: 'a', save_loc: '/s/a' }),
      run({ run_id: 'b', save_loc: '/s/b', state: 'completed' })], [appr]);
    expect(xs[0]!.key).toBe('/s/b');
    expect(xs[0]!.attentionWhy).toEqual(['approval waiting']);
  });
  it('derives the lifecycle strip from runs', () => {
    const running = stages({ config: '/s/exp/config.yml', runs: [run({ jobs: started })] });
    expect(running.map((s) => s.status)).toEqual(['done', 'done', 'done', 'active', 'todo', 'todo']);
    const trained = stages({ config: '/s/exp/config.yml', runs: [run({ state: 'completed', jobs: started })] });
    expect(trained.map((s) => s.status)).toEqual(['done', 'done', 'done', 'done', 'next', 'todo']);
    const fresh = stages({ config: '/s/exp/config.yml', runs: [run({ state: 'queued' })] });
    expect(fresh.map((s) => s.status)).toEqual(['done', 'todo', 'todo', 'wait', 'todo', 'todo']);
    const stopped = stages({ config: 'c', runs: [run({ state: 'stopped', jobs: started })] });
    expect(stopped[3]!.status).toBe('fail');
  });
  it('edits the experiment config, never a run snapshot', () => {
    const resumed = run({ run_id: 'r2', config: '/s/exp/.credit/runs/train-1/config.yml' });
    const first = run({ run_id: 'r1', config: '/s/exp/config.yml' });
    expect(editablePath({ config: resumed.config, runs: [resumed, first] }, resumed))
      .toEqual({ path: '/s/exp/config.yml', snapshot: false });
    expect(editablePath({ config: resumed.config, runs: [resumed] }, resumed))
      .toEqual({ path: '/s/exp/.credit/runs/train-1/config.yml', snapshot: true });
  });
  it('labels and tones states', () => {
    expect(runLabel({ kind: 'preprocess', state: 'running' })).toBe('Preprocessing');
    expect(runLabel({ kind: 'train', state: 'stopped' })).toBe('Stopped');
    expect(toneOf('queued')).toBe('queue');
  });
});

describe('router', () => {
  it('round-trips experiment routes with slashes in the key', () => {
    const r = { view: 'exp' as const, key: '/glade/derecho/scratch/u/wx v3', tab: 'files' as const };
    expect(parseHash(href(r))).toEqual(r);
  });
  it('accepts the studio approve_url', () => {
    expect(parseHash('#approvals')).toEqual({ view: 'approvals' });
    expect(parseHash('#/x/%E0%A4%A')).toEqual({ view: 'home' });
    expect(parseHash('#/x/abc/bogus')).toEqual({ view: 'exp', key: 'abc', tab: 'monitor' });
  });
});

describe('logs', () => {
  const mark = { offset: 100, path: '/l/5014.log', tail: 'a\nb\nc\n' };
  it('drops live appends the first read already had', () => {
    let o = dropOverlap('line 1\nline 2\nline 3\n', 'line 2\nline 3\n');
    expect(o.add).toBe('');
    o = dropOverlap(o.tail, 'line 4\n');
    expect(o).toEqual({ add: 'line 4\n', tail: null });
    expect(dropOverlap('a\nb\n', 'b\nc\n')).toEqual({ add: 'c\n', tail: null });
    expect(dropOverlap(null, 'x')).toEqual({ add: 'x', tail: null });
  });
  it('drop appends the read already had, by offset', () => {
    expect(admitAppend(mark, { text: 'b\nc\n', path: '/l/5014.log', start: 90, offset: 100 }))
      .toEqual({ add: '', mark });
  });
  it('keep appends that start at the read offset, even when the text repeats', () => {
    expect(admitAppend(mark, { text: 'c\n', path: '/l/5014.log', start: 100, offset: 102 }))
      .toEqual({ add: 'c\n', mark: null });
  });
  it('match by text only for an append that straddles the read, or comes from another file', () => {
    expect(admitAppend(mark, { text: 'c\nd\n', path: '/l/5014.log', start: 98, offset: 104 }).add).toBe('d\n');
    expect(admitAppend(mark, { text: 'c\nd\n', path: '/l/other.log', start: 0, offset: 4 }).add).toBe('d\n');
    expect(admitAppend(mark, { text: 'b\n' }).add).toBe('');
    expect(admitAppend(null, { text: 'x\n' })).toEqual({ add: 'x\n', mark: null });
  });
  it('split the unfinished last line off a read', () => {
    expect(splitUnfinished('a\nEpoch 0: 2%')).toEqual({ text: 'a\n', unfinished: 'Epoch 0: 2%' });
    expect(splitUnfinished('a\n')).toEqual({ text: 'a\n', unfinished: null });
  });
});

describe('budget', () => {
  it('says where a plan stands against the budgets', () => {
    const budget = (b: Partial<PlanBudget>): PlanBudget =>
      ({ per_plan: null, per_day: null, used_24h: null, over_plan: false, over_day: false, ...b });
    expect(budgetLine({ gpu_hours_estimate: 0.17,
      budget: budget({ per_plan: 50, per_day: 200, used_24h: 12 }) })).toEqual({
      text: '0.17 of 50 GPU-h per plan · 12 of 200 today', overPlan: false, overDay: false });
    // the studio decides what is over; this only formats it
    expect(budgetLine({ gpu_hours_estimate: 56, budget: budget({ per_plan: 50, over_plan: true }) })).toEqual({
      text: '56 of 50 GPU-h per plan', overPlan: true, overDay: false });
    expect(budgetLine({ gpu_hours_estimate: 8, budget: budget({ per_day: 10, used_24h: 5, over_day: true }) }))
      .toEqual({ text: '8 GPU-h · 5 of 10 today', overPlan: false, overDay: true });
    expect(budgetLine({ gpu_hours_estimate: 3, budget: null })).toEqual({ text: '3 GPU-h', overPlan: false,
      overDay: false });
    expect(budgetLine({ gpu_hours_estimate: null, budget: null })).toBeNull();
  });
  it('ask for a confirmation never below the estimate', () => {
    expect(confirmAmount(56)).toBe(56);
    expect(confirmAmount(16.666666)).toBe(16.67);
    expect(confirmAmount(16.661)).toBe(16.67);
    expect(isPerPlanRefusal({ code: 'over_budget', message: 'x', data: { kind: 'per_plan' } })).toBe(true);
    expect(isPerPlanRefusal({ code: 'over_budget', message: 'over the per-plan limit of 50' })).toBe(false);
    expect(isPerPlanRefusal({ code: 'over_budget', message: 'daily', data: { kind: 'per_day' } })).toBe(false);
  });
});

describe('loss tail', () => {
  it('reads the snapshot tail, NaN included, and nothing for a run without one', () => {
    const t = lossTail(run({ epoch_tail: { metric: 'valid_loss', epochs: [3, 4, 5], values: [0.5, 'NaN', 0.4] } }));
    expect(t?.metric).toBe('valid_loss');
    expect(t?.values[0]).toBe(0.5);
    expect(Number.isNaN(t?.values[1])).toBe(true);
    expect(t?.last).toBe(0.4);
    expect(lossTail(run({}))).toBeNull();
    expect(lossTail(run({ epoch_tail: { metric: 'valid_loss', epochs: [], values: [] } }))).toBeNull();
    expect(lossTail(null)).toBeNull();
  });
});
