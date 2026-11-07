// The experiment rail (DESIGN §5.2): New experiment, the list (needs-you first), View all, and where experiments come
// from. The GUI never widens the folders itself: that is `credit remote-setup`, on the host.

import { href, route } from '../lib/router';
import { experiments, hosts, runsLoaded } from '../state/store';
import { railOpen } from './TopBar';
import { StateDot } from './ui';

export function Rail() {
  const list = experiments.value;
  const r = route.value;
  const current = r.view === 'exp' ? r.key : null;
  const roots = [...new Set(hosts.value.flatMap((h) => h.hello?.allowed_roots ?? []))];
  const setup = hosts.value.find((h) => h.hello?.policy?.setup_command)?.hello?.policy?.setup_command
    ?? 'credit remote-setup';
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
          {list.map((x) => (
            <a key={x.key} class="rail-item" data-guide="experiment" data-guide-key={x.key} href={href({ view: 'exp', key: x.key, tab: 'monitor' })}
              aria-current={x.key === current ? 'true' : undefined} onClick={close} title={x.saveLoc ?? x.name}>
              <StateDot tone={x.tone} />
              <span class="nm">{x.name}</span>
              <span class="sub">{x.label} · {x.where}{x.stale ? ' · stale' : ''}</span>
              {x.attention && x.attentionWhy.some((w) => w.includes('approval') || w !== x.label.toLowerCase()) ? (
                <span class="why">{x.attentionWhy.filter((w) => w !== x.label.toLowerCase()).join(' · ')}</span>
              ) : null}
            </a>
          ))}
        </div>
        <div class="rail-foot">
          {roots.length ? (
            <>
              <span>Runs and configs under:</span>
              {roots.map((p) => <code key={p}>{p}</code>)}
            </>
          ) : <span>The folders experiments come from are listed once a host is connected.</span>}
          <span>Add folders with <code>{setup}</code> on the host.</span>
        </div>
      </div>
    </nav>
  );
}
