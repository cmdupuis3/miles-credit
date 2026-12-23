/// <reference types="vite/client" />
import { describe, expect, it } from 'vitest';
import { GUIDE_FIXED_TARGETS, type Experiment as ExperimentRow, type GuideStep, type RunSnapshot } from '../api/types.gen';
import { joinExperiments } from './experiments';
import { experimentPage, marks, placement, stepName, tabFor } from './guide';

function run(p: Partial<RunSnapshot>): RunSnapshot {
  return {
    run_id: 'train-1', host: 'casper', name: 'exp', kind: 'train', state: 'running', detail: '', health: ['ok'],
    health_notes: [], created: '2026-11-04T10:00:00Z', created_by: 'cli', config: '/s/exp/config.yml',
    save_loc: '/s/exp', run_dir: '/s/exp/.credit/runs/train-1', target: {}, epochs_total: 10, epochs_per_job: 5,
    epochs_left: null, chain_left: null, jobs: [], progress: null, latest_epoch: null, epoch_tail: null, best: null,
    last_checkpoint: null, stop_reason: null, error: null, parent_run_id: null, as_of: '2026-11-04T12:00:00Z',
    stale: false, cli: null, cli_actions: { resume: null, cancel: null, cancel_pending: null, rollout: null },
    rollout: null,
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

const list = joinExperiments([row({ key: '/s/exp', run_ids: ['train-1'] }), row({ key: '/s/other', run_ids: ['train-2'] })],
  [run({}), run({ run_id: 'train-2', save_loc: '/s/other', name: 'other' })], []);
const step = (target: string, p: Partial<GuideStep> = {}): GuideStep =>
  ({ id: 'g-1', target, note: '', save_loc: null, run_id: null, ...p });

describe('guide steps', () => {
  it('know which tab a target lives on', () => {
    expect(tabFor('field:trainer.num_epoch')).toBe('setup');
    expect(tabFor('button:submit')).toBeNull(); // in the launch dialog, which any tab opens
    expect(tabFor('button:cancel')).toBeNull(); // in the header
    expect(tabFor('tab:inference')).toBe('inference');
    expect(tabFor('tab:results')).toBe('inference'); // an older name
    expect(tabFor('panel:rollouts')).toBe('inference');
    expect(tabFor('panel:loss')).toBe('training');
    expect(experimentPage('nav:approvals')).toBe(false);
    expect(experimentPage('button:save')).toBe(true);
  });

  it('say whether the element is on the open page, and where to go if not', () => {
    const save = step('button:save', { run_id: 'train-1' });
    expect(placement(save, { view: 'exp', key: '/s/exp', tab: 'setup' }, list)).toEqual({ here: true });
    expect(placement(save, { view: 'exp', key: '/s/exp', tab: 'training' }, list)).toEqual(
      { here: false, go: { view: 'exp', key: '/s/exp', tab: 'setup' }, where: 'exp · Setup' });
    expect(placement(save, { view: 'exp', key: '/s/other', tab: 'setup' }, list)).toMatchObject({ here: false });
    expect(placement(step('button:cancel', { run_id: 'train-1' }), { view: 'exp', key: '/s/exp', tab: 'files' }, list))
      .toEqual({ here: true });
    // A tab is there on any tab of its experiment.
    expect(placement(step('tab:setup', { save_loc: '/s/exp' }), { view: 'exp', key: '/s/exp', tab: 'files' }, list))
      .toEqual({ here: true });
    expect(placement(step('approval:appr-1'), { view: 'all' }, list)).toMatchObject({ here: false, where: 'Approvals' });
    expect(placement(step('nav:activity'), { view: 'all' }, list)).toEqual({ here: true });
    // No experiment named: whichever is open.
    expect(placement(step('panel:log'), { view: 'exp', key: '/s/other', tab: 'training' }, list)).toEqual({ here: true });
    expect(placement(step('panel:log'), { view: 'all' }, list)).toMatchObject({ here: false, go: null });
  });

  it('match the rail entry of the named experiment only', () => {
    const el = (g: string, k?: string) => ({ getAttribute: (n: string) => (n === 'data-guide' ? g : k ?? null) });
    const s = step('experiment', { run_id: 'train-2' });
    expect(marks(el('experiment', '/s/other'), s, list)).toBe(true);
    expect(marks(el('experiment', '/s/exp'), s, list)).toBe(false);
    expect(marks(el('button:save'), step('button:save'), list)).toBe(true);
    expect(stepName(s, list)).toBe('other');
    expect(stepName(step('field:trainer.num_epoch'), list)).toBe('the num_epoch field');
    expect(stepName(step('tab:setup'), list)).toBe('the Setup tab');
    expect(stepName(step('tab:config'), list)).toBe('the Setup tab'); // an older name
  });

  it('cover every fixed target the studio accepts with a data-guide in the GUI', () => {
    const sources = Object.values(import.meta.glob('../**/*.tsx', { query: '?raw', import: 'default', eager: true }))
      .join('\n') as string;
    const missing = GUIDE_FIXED_TARGETS.filter((t) => !sources.includes(`data-guide="${t}"`));
    expect(missing).toEqual([]);
    for (const pattern of ['data-guide={`tab:${', 'data-guide={guide}', 'data-guide={`approval:${',
      'data-guide={`button:connect:${', 'data-guide="experiment" data-guide-key=']) {
      expect(sources.includes(pattern), pattern).toBe(true);
    }
  });
});
