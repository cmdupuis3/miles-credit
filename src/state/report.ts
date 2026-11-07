// Log something only the page knows in the studio's activity log (DESIGN §5.10). The studio sets the actor from the
// session, so this is always the person. Best effort: a lost entry never gets in their way. Its own module so shared
// components can use it without pulling in the rest of the bridge.

import { api } from '../api/client';
import type { ActivityRequest } from '../api/types.gen';

const MAX_TEXT = 300;

export function report(kind: string, text: string, refs: Omit<ActivityRequest, 'kind' | 'text'> = {}): void {
  const t = text.length > MAX_TEXT ? text.slice(0, MAX_TEXT - 1) + '…' : text;
  void api.reportActivity({ ...refs, kind, text: t }).catch(() => {});
}
