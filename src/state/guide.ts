// Claude's guide in the page (DESIGN §5.10, CONTRACTS "Guides"): the stack of things to click, top first. The studio
// holds it; this mirrors it from the event stream, and pops the top when the person clicks (or tabs) into its element.

import { signal } from '@preact/signals';
import { api } from '../api/client';
import type { GuideState, GuideStep } from '../api/types.gen';
import { marks } from '../lib/guide';
import { experiments, onGlobalEvent } from './store';

export const guide = signal<GuideState>({ steps: [], done: 0, skipped: 0, stopped: false });

/** The element the top step points at, if it's in the page and visible. */
export function topElement(): HTMLElement | null {
  const s = guide.value.steps[0];
  if (!s) return null;
  for (const el of document.querySelectorAll<HTMLElement>('[data-guide]')) {
    if (!marks(el, s, experiments.value)) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return el;
  }
  return null;
}

let lastPop = 0;

export function popGuide(s: GuideStep, how: 'clicked' | 'skipped'): void {
  const g = guide.value;
  if (g.steps[0]?.id !== s.id) return;
  lastPop = Date.now();
  guide.value = { ...g, steps: g.steps.slice(1), done: g.done + 1, skipped: g.skipped + (how === 'skipped' ? 1 : 0) };
  api.guidePop({ id: s.id, how }).then((next) => {
    guide.value = next;
  }, () => { /* the stream brings the studio's version */ });
}

export function stopGuide(): void {
  guide.value = { ...guide.value, steps: [], stopped: true };
  api.guideClear().then((g) => {
    guide.value = g;
  }, () => {});
}

let started = false;

export function startGuide(): void {
  if (started) return;
  started = true;
  // The guide waits in the studio, so a tab opened later picks it up.
  api.guide().then((g) => {
    guide.value = g;
  }, () => {});
  onGlobalEvent((ev) => {
    if (ev.type === 'studio.guide') guide.value = ev.data as unknown as GuideState;
  });
  // Clicking into the highlighted element (or tabbing into a field) is following the guide.
  const follow = (e: Event) => {
    const s = guide.value.steps[0];
    if (!s || Date.now() - lastPop < 300 || !(e.target instanceof Node)) return;
    const el = topElement();
    if (el && el.contains(e.target)) popGuide(s, 'clicked');
  };
  document.addEventListener('click', follow, true);
  document.addEventListener('focusin', follow, true);
}
