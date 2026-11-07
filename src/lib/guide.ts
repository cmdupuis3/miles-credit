// Claude's guide, the pure part (DESIGN §5.10, CONTRACTS Amendment 11): where a step's element lives, whether it's
// on the page the person has open, and how to name it. components/GuideHalo.tsx draws it; state/guide.ts pops it.

import type { GuideStep } from '../api/types.gen';
import type { Experiment, Tab } from './experiments';
import { TAB_LABEL } from './bridge';
import type { Route } from './router';

/** Targets that are always on screen (top bar, rail) or have their own page: no experiment needed. */
export function experimentPage(target: string): boolean {
  return !(target.startsWith('nav:') || target === 'button:sync' || target.startsWith('button:connect:') ||
    target.startsWith('approval:') || target === 'experiment');
}

/** The tab an experiment-page target lives on. */
export function tabFor(target: string): Tab {
  if (target.startsWith('tab:')) return target.slice(4) as Tab;
  if (target.startsWith('field:') || ['panel:changes', 'button:save', 'button:discard'].includes(target)) return 'config';
  if (target === 'panel:plan' || target === 'button:submit') return 'launch';
  if (target === 'panel:rollouts') return 'results';
  return 'monitor';
}

/** The experiment a step names, by run or save_loc. */
export function stepExperiment(s: Pick<GuideStep, 'run_id' | 'save_loc'>, list: Experiment[]): Experiment | null {
  if (s.run_id) {
    const x = list.find((e) => e.runs.some((r) => r.run_id === s.run_id));
    if (x) return x;
  }
  return s.save_loc ? list.find((e) => e.saveLoc === s.save_loc) ?? null : null;
}

export type Placement = { here: true } | { here: false; go: Route | null; where: string };

/** Is the step's element on the page the person has open? If not, where to go for it. */
export function placement(s: GuideStep, r: Route, list: Experiment[]): Placement {
  const t = s.target;
  if (t.startsWith('approval:')) {
    return r.view === 'approvals' ? { here: true } : { here: false, go: { view: 'approvals' }, where: 'Approvals' };
  }
  if (!experimentPage(t)) return { here: true };
  const x = stepExperiment(s, list);
  const tab = tabFor(t);
  const onTab = (key: string) => r.view === 'exp' && r.key === key && (t.startsWith('tab:') || r.tab === tab);
  if (x) {
    if (onTab(x.key)) return { here: true };
    return { here: false, go: { view: 'exp', key: x.key, tab: t.startsWith('tab:') ? 'monitor' : tab },
      where: t.startsWith('tab:') ? x.name : `${x.name} · ${TAB_LABEL[tab]}` };
  }
  if (s.run_id || s.save_loc) return { here: false, go: null, where: 'an experiment the studio doesn\'t list yet' };
  // No experiment named: whichever one is open.
  if (r.view === 'exp' && (t.startsWith('tab:') || r.tab === tab)) return { here: true };
  return { here: false, go: r.view === 'exp' ? { ...r, tab } : null,
    where: r.view === 'exp' ? `the ${TAB_LABEL[tab]} tab` : 'an experiment page' };
}

/** Does this element carry the step's target? (The rail's experiments also carry their key.) */
export function marks(el: { getAttribute(n: string): string | null }, s: GuideStep, list: Experiment[]): boolean {
  if (el.getAttribute('data-guide') !== s.target) return false;
  if (s.target !== 'experiment') return true;
  return el.getAttribute('data-guide-key') === stepExperiment(s, list)?.key;
}

const NAMES: Record<string, string> = {
  'nav:new': 'New experiment', 'nav:all': 'View all', 'nav:approvals': 'Approvals', 'nav:activity': 'Activity',
  'button:sync': 'the sync status', 'panel:loss': 'the loss chart', 'panel:vars': 'the per-variable table',
  'panel:log': 'the log', 'panel:jobs': 'the job chain', 'button:resume': 'Resume', 'button:cancel': 'Cancel',
  'panel:changes': 'the list of changes', 'button:save': 'Save', 'button:discard': 'Discard',
  'panel:plan': 'the job plan', 'button:submit': 'Submit', 'panel:rollouts': 'the rollouts',
};

/** How the guide bar names a step: "the Config tab", "the num_epoch field", "Save". */
export function stepName(s: GuideStep, list: Experiment[]): string {
  const t = s.target;
  if (t === 'experiment') return stepExperiment(s, list)?.name ?? 'the experiment';
  if (t.startsWith('tab:')) return `the ${TAB_LABEL[t.slice(4) as Tab] ?? t.slice(4)} tab`;
  if (t.startsWith('field:')) return `the ${t.slice(6).split('.').pop()} field`;
  if (t.startsWith('approval:')) return 'the approval';
  if (t.startsWith('button:connect:')) return `Connect for ${t.slice(15)}`;
  return NAMES[t] ?? t;
}
