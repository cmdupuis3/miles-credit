// All experiments (DESIGN §5.3): status, epoch progress, validation-loss sparkline and best, where, updated.
// Everything comes from the run snapshots, the sparkline included (their `epoch_tail`): no other reads.

import { Pill, Spark, StaleBadge } from '../components/ui';
import { defaultTab, type Experiment } from '../lib/experiments';
import { ago, pct, sig, toNum } from '../lib/format';
import { lossTail } from '../lib/metrics';
import { href, navigate } from '../lib/router';
import { experiments, now, runsError, runsLoaded } from '../state/store';
import { EmptyRuns } from './Empty';

function epochs(x: Experiment): { done: number; total: number } | null {
  const t = x.train;
  if (!t || !t.epochs_total) return null;
  const e = toNum(t.latest_epoch?.epoch);
  return { done: e === null ? 0 : e + 1, total: t.epochs_total };
}

export function AllExperiments() {
  const list = experiments.value;
  const needs = list.filter((x) => x.attention).length;
  const manyHosts = new Set(list.map((x) => x.host)).size > 1;
  if (runsLoaded.value && !list.length) return <EmptyRuns error={runsError.value} />;
  return (
    <section class="work" aria-labelledby="all-h">
      <div class="xhead">
        <h1 id="all-h">All experiments</h1>
        <span class="muted small">{list.length} experiment{list.length === 1 ? '' : 's'}
          {needs ? `, ${needs} need${needs === 1 ? 's' : ''} you` : ''}</span>
      </div>
      <div class="panel tbl-wrap">
        <table>
          <thead>
            <tr>
              <th>Experiment</th><th>Status</th><th>Epochs</th><th>Validation loss</th><th class="r">Best</th>
              {manyHosts ? <th>Where</th> : null}<th>Updated</th>
            </tr>
          </thead>
          <tbody>
            {list.map((x) => {
              const ep = epochs(x);
              const tail = lossTail(x.train);
              const best = toNum(x.train?.best?.value);
              const vl = tail?.last ?? toNum(x.train?.latest_epoch?.valid_loss);
              const tab = defaultTab(x);
              return (
                <tr key={x.key} class="click" onClick={() => navigate({ view: 'exp', key: x.key, tab })}>
                  <td>
                    <a class="mono" href={href({ view: 'exp', key: x.key, tab })}
                      onClick={(e) => e.stopPropagation()}>{x.name}</a>
                  </td>
                  <td title={x.focus.detail}>
                    <Pill tone={x.tone}>{x.label}</Pill>
                    {x.attentionWhy.length ? <div class="small err-text">{x.attentionWhy.join(' · ')}</div> : null}
                  </td>
                  <td class="prog-cell">
                    {ep ? (
                      <>
                        <span class="num">{ep.done} / {ep.total}</span>
                        <div class="bar"><i style={{ width: `${pct(ep.done, ep.total)}%` }} /></div>
                      </>
                    ) : <span class="faint">—</span>}
                  </td>
                  <td class="num">
                    <div class="row">
                      {tail ? <Spark values={tail.values} width={64}
                        label={`${tail.metric} over the last ${tail.values.length} epochs`} /> : null}
                      <span>{vl === null ? '—' : sig(vl)}</span>
                    </div>
                  </td>
                  <td class="r num">{best === null ? '—' : sig(best)}</td>
                  {manyHosts ? <td>{x.where}</td> : null}
                  <td class="nowrap">
                    {ago(x.updated, now.value)}
                    {x.stale ? <div><StaleBadge>stale</StaleBadge></div> : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}
