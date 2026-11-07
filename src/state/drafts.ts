// Unsaved config edits, kept per file while the page is open: switching tabs or experiments doesn't lose them, and
// leaving the page with edits asks first. Nothing is stored beyond this tab (DESIGN §2: the files on HPC are the truth).

import { computed, signal } from '@preact/signals';
import type { ConfigText, EditOp } from '../api/types.gen';
import { diffOps } from '../lib/yamlops';

export interface Draft {
  host: string;
  path: string;
  /** The file as last read from HPC. */
  base: ConfigText;
  baseValue: unknown;
  /** The edited value. */
  value: unknown;
  /** Sections open as YAML: the text being typed (it may not parse yet). */
  yaml: Record<string, string>;
}

export const drafts = signal<Record<string, Draft>>({});

export function draftKey(host: string, path: string): string {
  return `${host}:${path}`;
}

export function putDraft(d: Draft): void {
  drafts.value = { ...drafts.value, [draftKey(d.host, d.path)]: d };
}

export function dropDraft(host: string, path: string): void {
  const { [draftKey(host, path)]: _gone, ...rest } = drafts.value;
  drafts.value = rest;
}

const opsMemo = new WeakMap<Draft, EditOp[]>();

/** The edit ops a draft stands for (memoized per draft object). */
export function opsOf(d: Draft): EditOp[] {
  let ops = opsMemo.get(d);
  if (!ops) {
    ops = diffOps(d.baseValue, d.value);
    opsMemo.set(d, ops);
  }
  return ops;
}

export function pendingFor(host: string, path: string | null): number {
  if (!path) return 0;
  const d = drafts.value[draftKey(host, path)];
  return d ? opsOf(d).length : 0;
}

const unsaved = computed(() => Object.values(drafts.value).some((d) => opsOf(d).length > 0));

if (typeof window !== 'undefined') {
  window.addEventListener('beforeunload', (e) => {
    if (unsaved.value) e.preventDefault();
  });
}
