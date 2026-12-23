// "Edit trainer.train_batch_size": another view asks the Setup tab to open a config field. The Config view opens the
// field's section, scrolls to it and focuses it, then clears the request.

import { signal } from '@preact/signals';
import { navigate } from '../lib/router';

export interface FieldRequest {
  /** The experiment (its key). */
  key: string;
  /** Dotted config path, e.g. trainer.train_batch_size. */
  path: string;
}

export const fieldRequest = signal<FieldRequest | null>(null);

export function editConfigField(key: string, path: string): void {
  fieldRequest.value = { key, path };
  navigate({ view: 'exp', key, tab: 'setup' });
}
