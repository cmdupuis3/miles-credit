// Which run each experiment's tabs show, when the person picked one from the run menu; else the experiment's focus
// run. Shared by the Experiment view and the bridge (state/bridge.ts), which tells Claude what's on screen.

import { signal } from '@preact/signals';
import type { RunSnapshot } from '../api/types.gen';
import type { Experiment } from '../lib/experiments';

const picked = signal<Record<string, string>>({});

export function selectedRun(x: Experiment): RunSnapshot {
  const id = picked.value[x.key];
  return x.runs.find((r) => r.run_id === id) ?? x.focus;
}

export function pickRun(x: Experiment, runId: string): void {
  picked.value = { ...picked.value, [x.key]: runId };
}
