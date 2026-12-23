import { describe, expect, it } from 'vitest';
import type { Approval, Experiment as ExperimentRow, PlanBudget, RunSnapshot } from '../api/types.gen';
import { budgetLine, confirmAmount, isPerPlanRefusal } from './budget';
import { editablePath, joinExperiments, runLabel, toneOf } from './experiments';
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
    cli_actions: { resume: null, cancel: null, cancel_pending: null, rollout: null }, rollout: null,
    ...p,
  };
}

function row(p: Partial<ExperimentRow> & Pick<ExperimentRow, 'key' | 'run_ids'>): ExperimentRow {
  return {
    name: p.key.split('/').pop()!, save_loc: p.key, config: null, host: 'casper', focus_run_id: p.run_ids[0]!,
    train_run_id: null, attention: [], approval_ids: [], updated: null, stale: false, stages: [], editable_config: null,
    editable_config_is_snapshot: false, ...p,
  };
}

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
  it('joins the studio\'s experiments with the runs and approvals, and labels them', () => {
    const appr = { approval_id: 'appr-1', action: 'cancel_run', host: 'casper', args: { run_id: 'b' },
      summary: { title: 'Cancel run b' }, state: 'pending', requested_by: 'claude', created_at: 0, expires_at: 0,
      decided_at: null, decided_by: null, result: null, error: null } as Approval;
    const rows = [
      row({ key: '/s/b', run_ids: ['b', 'b0'], focus_run_id: 'b', train_run_id: 'b', attention: ['approval waiting'],
        approval_ids: ['appr-1'], updated: '2026-11-04T12:00:00Z',
        stages: [{ key: 'train', status: 'done', why: 'train run b is completed' }] }),
      row({ key: '/s/r', run_ids: ['r'] }),
      row({ key: '/s/gone', run_ids: ['nope'] }),
    ];
    const runs = [run({ run_id: 'b', save_loc: '/s/b', state: 'completed' }),
      run({ run_id: 'b0', save_loc: '/s/b', state: 'stopped' }),
      run({ run_id: 'r', kind: 'rollout', save_loc: '/s/r', state: 'completed', target: { cluster: 'derecho' } }),
      run({ run_id: 'new', save_loc: '/s/r', state: 'queued' })]; // just started: not in the list yet
    const xs = joinExperiments(rows, runs, [appr]);
    expect(xs.map((x) => x.key)).toEqual(['/s/b', '/s/r']);
    expect(xs[0]).toMatchObject({ label: 'Trained', tone: 'done', where: 'Casper', attention: true,
      attentionWhy: ['approval waiting'], updated: Date.parse('2026-11-04T12:00:00Z') });
    expect(xs[0]!.runs.map((r) => r.run_id)).toEqual(['b', 'b0']);
    expect(xs[0]!.train?.run_id).toBe('b');
    expect(xs[0]!.approvals).toEqual([appr]);
    expect(xs[0]!.stages).toEqual([{ key: 'train', label: 'Train', cmd: 'credit submit', tab: 'training',
      status: 'done', why: 'train run b is completed' }]);
    expect(xs[1]).toMatchObject({ label: 'Rolled out', where: 'Derecho', attention: false, train: null });
    expect(xs[1]!.runs.map((r) => r.run_id)).toEqual(['new', 'r']);
  });
  it('edits the experiment config, never a run snapshot', () => {
    const snap = '/s/exp/.credit/runs/train-1/config.yml';
    const own = { editableConfig: '/s/exp/config.yml', editableConfigIsSnapshot: false };
    expect(editablePath(own, run({ config: snap }))).toEqual({ path: '/s/exp/config.yml', snapshot: false });
    expect(editablePath(own, run({ config: '/s/exp/rollout.yml' })))
      .toEqual({ path: '/s/exp/rollout.yml', snapshot: false });
    const none = { editableConfig: snap, editableConfigIsSnapshot: true };
    expect(editablePath(none, run({ config: snap }))).toEqual({ path: snap, snapshot: true });
    expect(editablePath(none, run({ config: null }))).toEqual({ path: snap, snapshot: true });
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
    expect(parseHash('#/x/abc/bogus')).toEqual({ view: 'exp', key: 'abc', tab: 'training' });
    expect(parseHash('#/x/abc/config')).toEqual({ view: 'exp', key: 'abc', tab: 'setup' });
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
