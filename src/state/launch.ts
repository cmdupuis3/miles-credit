// Launching is an action of a lifecycle stage (Training → Start training or Resume, Inference → Roll out, Setup →
// Preprocess), not a tab: any view asks for the launch dialog here, and the experiment page shows it (views/Launch.tsx).

import { signal } from '@preact/signals';
import type { RunKind } from '../api/types.gen';

export interface LaunchRequest {
  /** The experiment it's for (its key), so the dialog closes when the person opens another. */
  key: string;
  kind: RunKind;
  /** Continue the selected train run from its last checkpoint (`--reload`). */
  resume?: boolean;
}

export const launchRequest = signal<LaunchRequest | null>(null);

export function openLaunch(r: LaunchRequest): void {
  launchRequest.value = r;
}

export function closeLaunch(): void {
  launchRequest.value = null;
}
