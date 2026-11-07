// All experiments (DESIGN §5.3): status with detail, epoch progress, validation-loss sparkline, where, updated.
// Everything comes from the run snapshots, the sparkline included (their `epoch_tail`): no other reads.

import { Pill, Spark, StaleBadge } from '../components/ui';
import type { Experiment } from '../lib/experiments';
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
  if (runsLoaded.value && !list.length) return <EmptyRuns error={runsError.value} />;
  return (
    <section class="work" aria-labelledby="all-h">
      <div class="xhead">
        <div>
          <h1 id="all-h">All experiments</h1>
          <p class="muted small">{list.length} experiment{list.length === 1 ? '' : 's'}
            {needs ? `, ${needs} need${needs === 1 ? 's' : ''} you` : ''}. An experiment is a <code>save_loc</code>:
            the runs submitted into it and the files they wrote.</p>
        </div>
      </div>
      <div class="panel tbl-wrap">
        <table>
          <thead>
            <tr>
              <th>Experiment</th><th>Status</th><th>Progress</th><th>Valid loss</th><th>Where</th><th>Updated</th>
            </tr>
          </thead>
          <tbody>
            {list.map((x) => {
              const ep = epochs(x);
              const tail = lossTail(x.train);
              const vl = tail ? tail.last : toNum(x.train?.latest_epoch?.valid_loss);
              const t = x.focus.target ?? {};
              const res = [t.nodes ? `${t.nodes} node${t.nodes === 1 ? '' : 's'}` : null,
                t.gpus ? `${t.gpus} GPU` : null].filter(Boolean).join(' · ');
              const go = href({ view: 'exp', key: x.key, tab: 'monitor' });
              return (
                <tr key={x.key} class="click" onClick={() => navigate({ view: 'exp', key: x.key, tab: 'monitor' })}>
                  <td>
                    <a class="mono" href={go} onClick={(e) => e.stopPropagation()}>{x.name}</a>
                    <div class="small faint">{x.runs.length} run{x.runs.length === 1 ? '' : 's'}</div>
                  </td>
                  <td>
                    <Pill tone={x.tone}>{x.label}</Pill>
                    <div class="small muted detail-cell">{x.focus.detail}</div>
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
                  <td>{x.where}<div class="small faint">{res}</div></td>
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
