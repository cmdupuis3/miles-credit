// Loss by epoch (DESIGN §5.5): epoch points from training_log.csv, the in-epoch line from train.progress, toggles for
// loss / rmse / lr, a best-epoch marker and a shaded "not run yet" region. The same data is available as a table.

import { useMemo, useState } from 'preact/hooks';
import uPlot from 'uplot';
import type { RunSnapshot } from '../../api/types.gen';
import { LineChart, type SeriesSpec } from '../../charts/LineChart';
import { ErrorNote } from '../../components/ui';
import { sci, sig, toNum } from '../../lib/format';
import { epochOf, shortName, type Row, type VarColumn } from '../../lib/metrics';
import type { ProgressPoints } from './data';

export type ChartMode = 'loss' | 'rmse' | 'lr';

function col(rows: Row[], name: string): (number | null)[] {
  return rows.map((r) => {
    const v = toNum(r[name]);
    return v === null || !Number.isFinite(v) ? null : v;
  });
}

export function LossPanel({ run, rows, rowsError, points, mode, setMode, varCol, varRows }: {
  run: RunSnapshot;
  rows: Row[];
  rowsError: unknown;
  points: ProgressPoints;
  mode: ChartMode;
  setMode: (m: ChartMode) => void;
  varCol: VarColumn | null;
  varRows: Row[];
}) {
  const [asTable, setAsTable] = useState(false);
  const total = run.epochs_total ?? null;
  const epochRows = mode === 'rmse' ? varRows : rows;
  const ex = epochRows.map((r) => (epochOf(r) ?? 0) + 1);
  const done = ex.length ? ex[ex.length - 1]! : 0;
  const inEpoch = points.x.length ? points.x[points.x.length - 1]! : 0;
  const reached = Math.max(done, inEpoch);

  const { data, series } = useMemo(() => {
    let tables: uPlot.AlignedData[] = [];
    let specs: SeriesSpec[] = [];
    const fmt = mode === 'lr' ? sci : (v: number) => sig(v);
    if (mode === 'loss') {
      tables = [[ex, col(rows, 'train_loss'), col(rows, 'valid_loss')] as uPlot.AlignedData];
      specs = [
        { label: 'train_loss', color: '--s1', points: true, format: fmt },
        { label: 'valid_loss', color: '--s2', points: true, format: fmt },
      ];
      if (points.x.length) {
        tables.push([points.x, points.loss] as uPlot.AlignedData);
        specs.push({ label: 'train (in epoch)', color: '--s1', width: 1, alpha: 0.4, format: fmt });
      }
    } else if (mode === 'lr') {
      tables = [[ex, col(rows, 'lr')] as uPlot.AlignedData];
      specs = [{ label: 'lr', color: '--s3', points: true, format: fmt }];
      if (points.x.length) {
        tables.push([points.x, points.lr] as uPlot.AlignedData);
        specs.push({ label: 'lr (in epoch)', color: '--s3', width: 1, alpha: 0.45, format: fmt });
      }
    } else if (varCol) {
      const twin = varCol.column.replace(/^valid_/, 'train_');
      const hasTwin = twin !== varCol.column && varRows.some((r) => r[twin] !== undefined);
      tables = [[ex, col(varRows, varCol.column), ...(hasTwin ? [col(varRows, twin)] : [])] as uPlot.AlignedData];
      specs = [{ label: `${varCol.split} ${varCol.metric}`, color: '--s2', points: true, format: fmt }];
      if (hasTwin) specs.push({ label: `train ${varCol.metric}`, color: '--s1', points: true, format: fmt });
    }
    const joined = tables.length > 1 ? uPlot.join(tables) : tables[0] ?? ([[]] as unknown as uPlot.AlignedData);
    return { data: joined, series: specs };
  }, [mode, rows, varRows, points, varCol?.column]);

  const best = run.best;
  const bestEpoch = toNum(best?.epoch);
  const marker = mode === 'loss' && bestEpoch !== null && best?.metric === 'valid_loss'
    ? { x: bestEpoch + 1, label: `best · epoch ${bestEpoch + 1}` } : null;
  const shade = total && reached < total
    ? { from: Math.max(reached, 0), to: total, label: `epochs ${Math.floor(reached) + 1}–${total} not run yet` } : null;
  const empty = !ex.length && !points.x.length;
  const varLabel = varCol ? (shortName(varCol.name) ?? varCol.name) : null;

  return (
    <div class="panel" data-guide="panel:loss">
      <div class="panel-h">
        <h2>{mode === 'loss' ? 'Loss by epoch' : mode === 'lr' ? 'Learning rate' : `${varLabel ?? 'Variable'} RMSE`}</h2>
        <div class="row">
          <div class="seg" role="group" aria-label="Chart">
            {(['loss', 'rmse', 'lr'] as ChartMode[]).map((m) => (
              <button type="button" key={m} aria-pressed={mode === m} disabled={m === 'rmse' && !varCol}
                title={m === 'rmse' && !varCol ? 'No per-variable columns in training_log.csv' : undefined}
                onClick={() => setMode(m)}>{m}</button>
            ))}
          </div>
          <button type="button" class="btn small ghost" aria-pressed={asTable} onClick={() => setAsTable(!asTable)}>
            {asTable ? 'Chart' : 'Table'}
          </button>
        </div>
      </div>
      <ErrorNote error={rowsError} />
      {empty ? (
        <div class="chart-empty">
          {run.state === 'queued' ? 'Waiting for the first job to start.' :
            'No epochs yet. The in-epoch line starts with the first batch; the first point lands when epoch 1 ends.'}
        </div>
      ) : asTable ? (
        <div class="tbl-wrap" style={{ maxHeight: '300px', overflow: 'auto' }}>
          <table>
            <thead>
              <tr><th class="r">Epoch</th>{series.filter((s) => s.points).map((s) => <th class="r" key={s.label}>
                {s.label}</th>)}</tr>
            </thead>
            <tbody>
              {ex.map((x) => (
                <tr key={x}>
                  <td class="r num">{x}</td>
                  {series.filter((s) => s.points).map((s, k) => {
                    const v = (data[k + 1] as (number | null)[] | undefined)?.[(data[0] as number[]).indexOf(x)];
                    return <td class="r num" key={s.label}>{v === null || v === undefined ? '—' :
                      s.format ? s.format(v) : sig(v)}</td>;
                  })}
                </tr>
              ))}
              {!ex.length ? <tr><td colSpan={3} class="muted">No epoch rows yet.</td></tr> : null}
            </tbody>
          </table>
          <span class="sr-only">{rows.length} rows</span>
        </div>
      ) : (
        <LineChart data={data} series={series} xLabel="epoch" xMin={0} xMax={total ?? undefined}
          marker={marker} shade={shade} height={270}
          formatX={(v) => (Number.isInteger(v) ? String(v) : v.toFixed(1))}
          ariaLabel={`${mode} by epoch for ${run.name}: ${ex.length} epochs${total ? ` of ${total}` : ''}. ` +
            'Use the Table button for the values.'} />
      )}
      <div class="row" style={{ justifyContent: 'space-between', marginTop: '6px' }}>
        <div class="legend">
          {series.map((s) => (
            <span key={s.label}>
              <i class={s.alpha && s.alpha < 1 ? 'thin' : ''} style={{ background: `var(${s.color})` }} />{s.label}
            </span>
          ))}
        </div>
        <span class="src">
          {mode === 'rmse' && varCol ? <code>{varCol.column}</code> : <>from <code>training_log.csv</code>, one row per
            epoch</>}
          {points.x.length && mode !== 'rmse' ? <> · in-epoch line from <code>train.progress</code></> : null}
        </span>
      </div>
    </div>
  );
}
