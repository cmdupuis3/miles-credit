// The experiment rail (DESIGN §5.2): New experiment, the list (needs-you first) with the one number that matters for
// each, and View all. Where experiments come from (the remote.yaml folders) is in each host's dialog and the empty
// states, not here.

import type { Experiment } from '../lib/experiments';
import { defaultTab } from '../lib/experiments';
import { sig, toNum } from '../lib/format';
import { href, route } from '../lib/router';
import { experiments, runsLoaded } from '../state/store';
import { railOpen } from './TopBar';
import { StateDot } from './ui';

/** The number that matters for the experiment now: epochs for training, inits for a rollout, the best loss once done. */
export function keyFact(x: Experiment): string | null {
  const r = x.focus;
  if (r.kind === 'train') {
    const total = r.epochs_total;
    const last = toNum(r.latest_epoch?.epoch);
    const done = last === null ? 0 : last + 1;
    if (r.state === 'completed') {
      const best = toNum(r.best?.value);
      return best !== null ? `best ${sig(best)}` : null;
    }
    if (!total || r.state === 'queued' || r.state === 'planned') return null;
    return r.state === 'running' ? `${done}/${total}` : `epoch ${done}/${total}`;
  }
  if (r.kind === 'rollout' || r.kind === 'realtime') {
    const p = r.rollout;
    if (r.state === 'running' && p?.inits_done !== null && p?.inits_done !== undefined) {
      return p.inits_total ? `${p.inits_done}/${p.inits_total} inits` : `${p.inits_done} inits`;
    }
  }
  return null;
}

export function Rail() {
  const list = experiments.value;
  const r = route.value;
  const current = r.view === 'exp' ? r.key : null;
  const manyHosts = new Set(list.map((x) => x.host)).size > 1;
  const close = () => {
    railOpen.value = false;
  };
  return (
    <nav class="rail" aria-label="Experiments" data-open={railOpen.value ? 'true' : 'false'}>
      <div class="rail-body">
        <a class="btn primary" data-guide="nav:new" href={href({ view: 'new' })} onClick={close}>New experiment</a>
        <div class="rail-head">
          <span class="eyebrow">Experiments</span>
          <a data-guide="nav:all" href={href({ view: 'all' })} onClick={close}>View all</a>
        </div>
        <div class="rail-list">
          {!runsLoaded.value ? <div class="rail-empty">Loading…</div> : null}
          {runsLoaded.value && !list.length ? <div class="rail-empty">No experiments yet.</div> : null}
          {list.map((x) => {
            const fact = keyFact(x);
            const why = x.attentionWhy.filter((w) => w !== x.label.toLowerCase());
            return (
              <a key={x.key} class="rail-item" data-guide="experiment" data-guide-key={x.key}
                href={href({ view: 'exp', key: x.key, tab: defaultTab(x) })}
                aria-current={x.key === current ? 'true' : undefined} onClick={close} title={x.saveLoc ?? x.name}>
                <StateDot tone={x.tone} />
                <span class="nm">{x.name}</span>
                <span class="sub">{[x.label, fact, manyHosts ? x.where : null, x.stale ? 'stale' : null]
                  .filter(Boolean).join(' · ')}</span>
                {x.attention && why.length ? <span class="why">{why.join(' · ')}</span> : null}
              </a>
            );
          })}
        </div>
      </div>
    </nav>
  );
}
