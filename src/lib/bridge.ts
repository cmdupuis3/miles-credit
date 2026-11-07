// The pure half of the bridge to Claude (DESIGN §5.10): what the page tells the studio it shows, how a view or an
// unsaved edit reads in the activity log, and where a show_in_studio banner points. state/bridge.ts does the I/O.

import type { EditOp, FocusRequest } from '../api/types.gen';
import type { Experiment, Tab } from './experiments';
import type { Route } from './router';

export const TAB_LABEL: Record<Tab, string> = {
  monitor: 'Monitor', config: 'Config', launch: 'Launch', results: 'Results', files: 'Files',
};

/** The activity-log line for landing on a page, or null for pages not worth a line. */
export function viewText(r: Route, x: Experiment | null): string | null {
  switch (r.view) {
    case 'all':
      return 'Opened All experiments';
    case 'approvals':
      return 'Opened Approvals';
    case 'activity':
      return 'Opened Activity';
    case 'new':
      return 'Opened New experiment';
    case 'exp':
      return `Opened ${x?.name ?? r.key} · ${TAB_LABEL[r.tab]}`;
    default:
      return null;
  }
}

export function draftText(path: string, n: number): string {
  return `Editing ${path}: ${n} unsaved change${n === 1 ? '' : 's'}`;
}

/** What the page shows, for Claude. The config and its unsaved edits ride along on the Config tab, or whenever there
 * are edits to the experiment's config. */
export function focusOf(r: Route, routeHash: string, x: Experiment | null, runId: string | null,
  config: { path: string | null; ops: EditOp[] }, visible: boolean): FocusRequest {
  const f: FocusRequest = { route: routeHash, view: r.view, visible };
  if (r.view === 'exp') {
    f.save_loc = x?.saveLoc ?? null;
    f.run_id = runId;
    f.tab = r.tab;
    if (config.path && (r.tab === 'config' || config.ops.length)) {
      f.config_path = config.path;
      f.draft_ops = config.ops.slice(0, 200);
    }
  }
  return f;
}

export interface ShowNote {
  seq: number;
  runId: string | null;
  saveLoc: string | null;
  tab: Tab;
  note: string;
  at: string;
}

const TABS: Tab[] = ['monitor', 'config', 'launch', 'results', 'files'];

/** A `studio.show` event's data as a banner, or null when it's malformed. */
export function showNote(seq: number, at: string, data: Record<string, unknown>): ShowNote | null {
  const runId = typeof data.run_id === 'string' && data.run_id ? data.run_id : null;
  const saveLoc = typeof data.save_loc === 'string' && data.save_loc ? data.save_loc : null;
  if (!runId && !saveLoc) return null;
  const tab = TABS.includes(data.tab as Tab) ? (data.tab as Tab) : 'monitor';
  return { seq, runId, saveLoc, tab, note: typeof data.note === 'string' ? data.note : '', at };
}

/** The experiment a banner points at: the one holding the run, else the one at the save_loc. */
export function showTarget(n: ShowNote, list: Experiment[]): Experiment | null {
  if (n.runId) {
    const x = list.find((e) => e.runs.some((r) => r.run_id === n.runId));
    if (x) return x;
  }
  return n.saveLoc ? list.find((e) => e.saveLoc === n.saveLoc) ?? null : null;
}
