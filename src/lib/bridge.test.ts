import { describe, expect, it } from 'vitest';
import type { Experiment as ExperimentRow, RunSnapshot } from '../api/types.gen';
import { draftText, focusOf, showNote, viewText } from './bridge';
import { findExperiment, joinExperiments } from './experiments';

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

const [x] = joinExperiments([row({ key: '/s/exp', run_ids: ['train-1', 'roll-1'] })],
  [run({}), run({ run_id: 'roll-1', kind: 'rollout', created: '2026-11-03T10:00:00Z' })], []);

describe('the bridge', () => {
  it('words views and drafts for the activity log', () => {
    expect(viewText({ view: 'exp', key: '/s/exp', tab: 'setup' }, x!)).toBe('Opened exp · Setup');
    expect(viewText({ view: 'approvals' }, null)).toBe('Opened Approvals');
    expect(viewText({ view: 'home' }, null)).toBeNull();
    expect(draftText('/s/exp/config.yml', 1)).toBe('Editing /s/exp/config.yml: 1 unsaved change');
  });

  it('sends the config and its edits only on Setup, or when there are edits', () => {
    const ops = [{ op: 'set' as const, path: 'trainer.num_epoch', value: 6 }];
    const cfg = focusOf({ view: 'exp', key: '/s/exp', tab: 'setup' }, '#/x', x!, 'train-1',
      { path: '/s/exp/config.yml', ops: [] }, true);
    expect(cfg).toMatchObject({ view: 'exp', save_loc: '/s/exp', run_id: 'train-1', tab: 'setup',
      config_path: '/s/exp/config.yml', draft_ops: [] });
    const mon = focusOf({ view: 'exp', key: '/s/exp', tab: 'training' }, '#/x', x!, 'train-1',
      { path: '/s/exp/config.yml', ops: [] }, true);
    expect(mon.config_path).toBeUndefined();
    const edited = focusOf({ view: 'exp', key: '/s/exp', tab: 'training' }, '#/x', x!, 'train-1',
      { path: '/s/exp/config.yml', ops }, false);
    expect(edited.draft_ops).toEqual(ops);
    expect(edited.visible).toBe(false);
    expect(focusOf({ view: 'all' }, '#/all', null, null, { path: null, ops: [] }, true)).toEqual(
      { route: '#/all', view: 'all', visible: true });
  });

  it('points banners at the experiment holding the run, and drops malformed ones', () => {
    const n = showNote(7, '2026-11-05T10:00:00Z', { run_id: 'roll-1', tab: 'inference', note: 'look' })!;
    expect(n).toMatchObject({ seq: 7, runId: 'roll-1', tab: 'inference', note: 'look' });
    // Older tab names still land on the matching tab.
    expect(showNote(11, '', { run_id: 'roll-1', tab: 'results' })?.tab).toBe('inference');
    expect(showNote(12, '', { run_id: 'roll-1', tab: 'config' })?.tab).toBe('setup');
    expect(findExperiment([x!], n.runId, n.saveLoc)?.key).toBe('/s/exp');
    expect(showNote(8, '', { tab: 'monitor' })).toBeNull();
    expect(showNote(9, '', { save_loc: '/s/exp', tab: 'dashboard' })?.tab).toBe('training');
    const nope = showNote(10, '', { run_id: 'nope' })!;
    expect(findExperiment([x!], nope.runId, nope.saveLoc)).toBeNull();
  });
});
