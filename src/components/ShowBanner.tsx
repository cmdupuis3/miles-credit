// Claude's show_in_studio, as a banner (DESIGN §5.10): Claude points, the person decides. Nothing navigates by
// itself, and the note is shown as text.

import { TAB_LABEL } from '../lib/bridge';
import { findExperiment } from '../lib/experiments';
import { clockTime } from '../lib/format';
import { navigate } from '../lib/router';
import { dismissShow, shows } from '../state/bridge';
import { experiments, pickRun } from '../state/store';

export function ShowBanners() {
  const list = shows.value;
  if (!list.length) return null;
  return (
    <div class="col" aria-live="polite">
      {[...list].reverse().map((n) => {
        const x = findExperiment(experiments.value, n.runId, n.saveLoc);
        const what = x ? `${x.name} · ${TAB_LABEL[n.tab]}` : n.runId ?? n.saveLoc ?? '';
        return (
          <div key={n.seq} class="banner info show-banner" role="status">
            <div class="bx">
              <span class="lead">Claude points you to {what}</span>
              {n.note ? <span class="detail show-note">{n.note}</span> : null}
              <div class="acts">
                <button type="button" class="btn small primary" disabled={!x} onClick={() => {
                  if (!x) return;
                  if (n.runId && x.runs.some((r) => r.run_id === n.runId)) {
                    // Show the run Claude meant, not the experiment's newest.
                    pickRun(x, n.runId);
                  }
                  navigate({ view: 'exp', key: x.key, tab: n.tab });
                  dismissShow(n.seq);
                }}>Open</button>
                <button type="button" class="btn small" onClick={() => dismissShow(n.seq)}>Dismiss</button>
                <span class="small muted">{clockTime(n.at, false)}{x ? '' : ' · not in the run list yet'}</span>
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}
