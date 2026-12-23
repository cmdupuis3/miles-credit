// Claude's guide, the pure part (DESIGN §5.10, CONTRACTS "Guides"): where a step's element lives, whether it's
// on the page the person has open, and how to name it. components/GuideHalo.tsx draws it; state/guide.ts pops it.

import type { GuideStep } from '../api/types.gen';
import { defaultTab, findExperiment, tabNamed, type Experiment, type Tab } from './experiments';
import { TAB_LABEL } from './bridge';
import type { Route } from './router';

/** Targets that are always on screen (top bar, rail) or have their own page: no experiment needed. */
export function experimentPage(target: string): boolean {
  return !(target.startsWith('nav:') || target === 'button:sync' || target.startsWith('button:connect:') ||
    target.startsWith('approval:') || target === 'experiment');
}

/** Targets on every tab of an experiment: the header's Cancel, and the launch dialog any tab's stage action opens. */
export const ANY_TAB_TARGETS = new Set(['button:cancel', 'button:launch', 'panel:plan', 'button:submit']);

/** The tab an experiment-page target lives on; null when it's on every tab (ANY_TAB_TARGETS). */
export function tabFor(target: string): Tab | null {
  if (target.startsWith('tab:')) return tabNamed(target.slice(4)) ?? 'training';
  if (target.startsWith('field:') || ['panel:changes', 'button:save', 'button:discard'].includes(target)) return 'setup';
  if (target === 'panel:rollouts') return 'inference';
  if (ANY_TAB_TARGETS.has(target)) return null;
  return 'training';
}

export type Placement = { here: true } | { here: false; go: Route | null; where: string };

/** Is the step's element on the page the person has open? If not, where to go for it. */
export function placement(s: GuideStep, r: Route, list: Experiment[]): Placement {
  const t = s.target;
  if (t.startsWith('approval:')) {
    return r.view === 'approvals' ? { here: true } : { here: false, go: { view: 'approvals' }, where: 'Approvals' };
  }
  if (!experimentPage(t)) return { here: true };
  const x = findExperiment(list, s.run_id, s.save_loc);
  const tab = tabFor(t);
  const anyTab = t.startsWith('tab:') || tab === null;
  const onTab = (key: string) => r.view === 'exp' && r.key === key && (anyTab || r.tab === tab);
  if (x) {
    if (onTab(x.key)) return { here: true };
    return { here: false, go: { view: 'exp', key: x.key, tab: anyTab ? defaultTab(x) : tab! },
      where: anyTab ? x.name : `${x.name} · ${TAB_LABEL[tab!]}` };
  }
  if (s.run_id || s.save_loc) return { here: false, go: null, where: 'an experiment the studio doesn\'t list yet' };
  // No experiment named: whichever one is open.
  if (r.view === 'exp' && (anyTab || r.tab === tab)) return { here: true };
  return { here: false, go: r.view === 'exp' ? { ...r, tab: tab ?? r.tab } : null,
    where: r.view === 'exp' ? `the ${TAB_LABEL[tab ?? r.tab]} tab` : 'an experiment page' };
}

/** Does this element carry the step's target? (The rail's experiments also carry their key.) */
export function marks(el: { getAttribute(n: string): string | null }, s: GuideStep, list: Experiment[]): boolean {
  if (el.getAttribute('data-guide') !== s.target) return false;
  if (s.target !== 'experiment') return true;
  return el.getAttribute('data-guide-key') === findExperiment(list, s.run_id, s.save_loc)?.key;
}

const NAMES: Record<string, string> = {
  'nav:new': 'New experiment', 'nav:all': 'View all', 'nav:approvals': 'Approvals', 'nav:activity': 'Activity',
  'button:sync': 'the sync status', 'panel:loss': 'the loss chart', 'panel:vars': 'the per-variable table',
  'panel:log': 'the log', 'panel:jobs': 'the job chain', 'button:resume': 'Resume', 'button:cancel': 'Cancel',
  'button:launch': 'the launch button',
  'panel:changes': 'the list of changes', 'button:save': 'Save', 'button:discard': 'Discard',
  'panel:plan': 'the job plan', 'button:submit': 'Submit', 'panel:rollouts': 'the rollouts',
};

/** How the guide bar names a step: "the Setup tab", "the num_epoch field", "Save". */
export function stepName(s: GuideStep, list: Experiment[]): string {
  const t = s.target;
  if (t === 'experiment') return findExperiment(list, s.run_id, s.save_loc)?.name ?? 'the experiment';
  if (t.startsWith('tab:')) return `the ${TAB_LABEL[tabNamed(t.slice(4)) ?? 'training']} tab`;
  if (t.startsWith('field:')) return `the ${t.slice(6).split('.').pop()} field`;
  if (t.startsWith('approval:')) return 'the approval';
  if (t.startsWith('button:connect:')) return `Connect for ${t.slice(15)}`;
  return NAMES[t] ?? t;
}
