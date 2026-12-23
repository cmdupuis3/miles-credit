// Per-variable metrics (DESIGN §5.5): the latest validation value, a trend over epochs, and the trainer's live running
// mean (train.vars). Clicking a row charts it. Where the columns come from shows only when there are none.

import type { RunSnapshot } from '../../api/types.gen';
import { ErrorNote, Spark } from '../../components/ui';
import { ago, sig, toNum } from '../../lib/format';
import { shortName, type VarColumn } from '../../lib/metrics';
import { now } from '../../state/store';
import type { VarData } from './data';

export function VarPanel({ run, data, selected, onSelect }: {
  run: RunSnapshot;
  data: VarData;
  selected: string | null;
  onSelect: (c: VarColumn) => void;
}) {
  const { cols, rows, live } = data;
  const last = rows[rows.length - 1];
  const liveOf = (c: VarColumn): number | null => {
    if (!live) return null;
    const train = c.column.replace(/^valid_/, 'train_');
    const i = live.schema.indexOf(train);
    return i < 0 ? null : live.values[i] ?? null;
  };
  const metric = cols[0]?.metric.toUpperCase() ?? 'RMSE';
  const isLive = run.state === 'running' && live !== null;
  return (
    <div class="panel" data-guide="panel:vars">
      <div class="panel-h">
        <h2>Per-variable {metric}</h2>
      </div>
      <ErrorNote error={data.error} />
      {data.loading ? <p class="muted small">Loading…</p> : null}
      {!data.loading && !cols.length ? (
        <p class="muted small">No per-variable columns in <code>training_log.csv</code>. They are written when
          {' '}<code>trainer.save_metric_vars</code> is true.</p>
      ) : null}
      {cols.length ? (
        <div class="tbl-wrap">
          <table class="vars">
            <thead>
              <tr>
                <th>Var</th>
                <th class="r">{cols[0]!.split} {cols[0]!.metric}</th>
                <th>Trend</th>
                {isLive && live ? <th class="r" title={`The trainer's running mean for the epoch in progress ` +
                  `(train.vars), updated ${ago(live.at, now.value)}`}>now</th> : null}
              </tr>
            </thead>
            <tbody>
              {cols.map((c) => {
                const series = rows.map((r) => toNum(r[c.column]));
                const v = last ? toNum(last[c.column]) : null;
                const short = shortName(c.name);
                return (
                  <tr key={c.column} class={`click${selected === c.column ? ' sel' : ''}`} tabIndex={0}
                    aria-selected={selected === c.column}
                    onClick={() => onSelect(c)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        onSelect(c);
                      }
                    }}>
                    <td class="vn" title={`${c.column} (${c.group} · ${c.dim})`}>{short ? <b>{short}</b> : null}{c.name}</td>
                    <td class="r num">{sig(v)}</td>
                    <td><Spark values={series} label={`${c.name} over ${series.length} epochs`} /></td>
                    {isLive ? <td class="r num muted">{sig(liveOf(c))}</td> : null}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : null}
    </div>
  );
}
