// The GUI's half of the bridge to Claude (DESIGN §5.10). It tells the studio what's on screen (the focus Claude's
// get_studio_context reads) and logs what only the page knows: views, unsaved config edits, log searches, copied
// commands. The studio logs everything else the person does (approvals, Submit, saves) itself. It also holds the
// banners Claude sends with show_in_studio; the person decides whether to open them.

import { effect, signal } from '@preact/signals';
import { api } from '../api/client';
import { draftText, focusOf, showNote, viewText, type ShowNote } from '../lib/bridge';
import { editablePath } from '../lib/experiments';
import { href, route } from '../lib/router';
import { draftKey, drafts, opsOf } from './drafts';
import { report } from './report';
import { selectedRun } from './selection';
import { experiments, onGlobalEvent } from './store';

const HEARTBEAT_MS = 30_000; // the studio counts a tab as open for 75 s after a visible report
const FOCUS_SETTLE_MS = 400;
const VIEW_SETTLE_MS = 1500; // a page the person only clicked through isn't worth a line
const DRAFT_SETTLE_MS = 2500;

/** Banners from Claude's show_in_studio, newest last. */
export const shows = signal<ShowNote[]>([]);

export function dismissShow(seq: number): void {
  shows.value = shows.value.filter((n) => n.seq !== seq);
}

const visible = signal(typeof document === 'undefined' || document.visibilityState === 'visible');

let started = false;

export function startBridge(): void {
  if (started) return;
  started = true;
  document.addEventListener('visibilitychange', () => {
    visible.value = document.visibilityState === 'visible';
  });

  // ---- focus: sent when it changes, and as a heartbeat while visible -----------------------------------------
  let last = '';
  let focusTimer: ReturnType<typeof setTimeout> | undefined;
  const send = (body: string) => {
    void api.focus(JSON.parse(body)).catch(() => {});
  };
  effect(() => {
    const r = route.value;
    const x = r.view === 'exp' ? experiments.value.find((e) => e.key === r.key) ?? null : null;
    const run = x ? selectedRun(x) : null;
    const path = x && run ? editablePath(x, run).path : null;
    const d = run && path ? drafts.value[draftKey(run.host, path)] : undefined;
    const body = JSON.stringify(focusOf(r, href(r), x, run?.run_id ?? null, { path, ops: d ? opsOf(d) : [] },
      visible.value));
    if (body === last) return;
    last = body;
    clearTimeout(focusTimer);
    focusTimer = setTimeout(() => send(body), FOCUS_SETTLE_MS);
  });
  setInterval(() => {
    if (visible.value && last) send(last);
  }, HEARTBEAT_MS);

  // ---- views: one line per page the person stays on ---------------------------------------------------------
  let viewTimer: ReturnType<typeof setTimeout> | undefined;
  effect(() => {
    const r = route.value;
    clearTimeout(viewTimer);
    viewTimer = setTimeout(() => {
      const x = r.view === 'exp' ? experiments.peek().find((e) => e.key === r.key) ?? null : null;
      const text = viewText(r, x);
      if (!text) return;
      const run = x ? selectedRun(x) : null;
      report('view', text, { key: `view:${href(r)}`, save_loc: x?.saveLoc ?? null, run_id: run?.run_id ?? null,
        host: run?.host ?? null });
    }, VIEW_SETTLE_MS);
  });

  // ---- unsaved config edits: one entry per file, updated as it changes ----------------------------------------
  const counts = new Map<string, number>();
  const draftTimers = new Map<string, ReturnType<typeof setTimeout>>();
  effect(() => {
    for (const d of Object.values(drafts.value)) {
      const k = draftKey(d.host, d.path);
      const ops = opsOf(d);
      if ((counts.get(k) ?? 0) === ops.length) continue;
      counts.set(k, ops.length);
      clearTimeout(draftTimers.get(k));
      if (!ops.length) continue; // saved (the studio logs it) or discarded (Config logs it)
      draftTimers.set(k, setTimeout(() => {
        report('draft', draftText(d.path, ops.length), { key: `draft:${k}`, path: d.path, host: d.host,
          data: { ops: ops.slice(0, 20) } });
      }, DRAFT_SETTLE_MS));
    }
  });

  // ---- banners from Claude ----------------------------------------------------------------------------------
  onGlobalEvent((ev) => {
    if (ev.type !== 'studio.show') return;
    const n = showNote(ev.seq, ev.ts, ev.data);
    if (n) shows.value = [...shows.value.filter((s) => s.seq !== n.seq), n].slice(-3);
  });
}
