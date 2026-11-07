// Per-variable metrics (DESIGN §5.5): the latest validation value, a trend over epochs, and the trainer's live running
// mean (train.vars). Clicking a row charts it.

import type { RunSnapshot } from '../../api/types.gen';
import { ErrorNote, Spark } from '../../components/ui';
import { ago, sig, toNum } from '../../lib/format';
import { epochOf, shortName, type VarColumn } from '../../lib/metrics';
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
  const lastEpoch = last ? epochOf(last) : null;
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
        <span class="src">{lastEpoch !== null ? `epoch ${lastEpoch + 1}` : ''}</span>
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
                {isLive ? <th class="r" title="The trainer's running mean for the epoch in progress (train.vars)">
                  now</th> : null}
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
                    <td class="vn" title={c.column}>{short ? <b>{short}</b> : null}{c.name}
                      <div class="faint small">{c.group} · {c.dim}</div></td>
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
      <p class="src" style={{ marginTop: '8px' }}>
        Columns like <code>{cols[0]?.column ?? 'valid_rmse/ERA5/prognostic/3d/temperature'}</code>, written when
        {' '}<code>trainer.save_metric_vars</code> is true.
        {isLive && live ? ` Live column updated ${ago(live.at, now.value)}.` : ''}
      </p>
    </div>
  );
}
