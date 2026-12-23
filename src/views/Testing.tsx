// Testing (DESIGN §5.8): how good the model is. Until the studio has `scores` (WeatherBench2-style scorecards) and
// `render` (truth / prediction / difference maps), that's the validation metrics at the checkpoint you'd roll out —
// the best epoch — next to the latest, per variable.

import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import type { RunSnapshot } from '../api/types.gen';
import { Cli, ErrorNote, Spark, Spinner } from '../components/ui';
import type { Experiment } from '../lib/experiments';
import { shq, sig, toNum } from '../lib/format';
import { epochOf, perVarColumns, rowsOf, shortName, validTwins, type Row, type VarColumn } from '../lib/metrics';
import { selectedRun } from '../state/store';

function useEpochMetrics(run: RunSnapshot | null): { cols: VarColumn[]; rows: Row[]; loading: boolean; error: unknown } {
  const [cols, setCols] = useState<VarColumn[]>([]);
  const [rows, setRows] = useState<Row[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const latest = toNum(run?.latest_epoch?.epoch);
  useEffect(() => {
    if (!run) return;
    let active = true;
    setLoading(true);
    (async () => {
      try {
        const evs = await api.runEvents(run.run_id, { types: ['metrics.schema'], limit: 500 });
        const sc = (evs.events[evs.events.length - 1]?.data.columns as string[] | undefined) ?? [];
        const columns = sc.length ? ['epoch', 'valid_loss', ...validTwins(sc), ...sc] : undefined;
        const m = await api.metrics(run.run_id, { source: 'epoch', columns, max_age_s: 60 });
        if (!active) return;
        setCols(perVarColumns(m.columns));
        setRows(rowsOf(m));
        setError(null);
      } catch (e) {
        if (active) setError(e);
      }
      if (active) setLoading(false);
    })();
    return () => {
      active = false;
    };
  }, [run?.run_id, latest]);
  return { cols, rows, loading, error };
}

export function Testing({ x }: { x: Experiment }) {
  const s = selectedRun(x);
  const run = s.kind === 'train' ? s : x.train;
  const { cols, rows, loading, error } = useEpochMetrics(run);
  const config = x.config ?? 'config.yml';
  if (!run) {
    return (
      <div class="empty">
        <b>Nothing to test yet.</b>
        <span>Validation metrics appear here once a model has trained.</span>
      </div>
    );
  }
  const bestE = toNum(run.best?.epoch);
  const last = rows[rows.length - 1] ?? null;
  const lastE = last ? epochOf(last) : null;
  const bestRow = bestE !== null ? rows.find((r) => epochOf(r) === bestE) ?? null : null;
  const showBest = bestRow !== null && bestE !== lastE;
  const metric = cols[0] ? `${cols[0].split} ${cols[0].metric.toUpperCase()}` : 'RMSE';
  return (
    <>
      <div class="panel">
        <div class="panel-h">
          <h2>Validation by variable</h2>
          <span class="muted small">
            {bestE !== null ? `best ${String(run.best?.metric ?? 'validation loss')} ${sig(run.best?.value)} at epoch ${
              bestE + 1}` : 'no best epoch yet'}
            {run.state === 'running' ? ' · still training' : ''}
          </span>
        </div>
        <ErrorNote error={error} />
        {loading && !rows.length ? <p class="row small muted"><Spinner /> Reading the metrics…</p> : null}
        {!loading && !cols.length && !error ? (
          <p class="muted small">No per-variable columns in <code>training_log.csv</code>. They're written when
            {' '}<code>trainer.save_metric_vars</code> is true.</p>
        ) : null}
        {cols.length ? (
          <div class="tbl-wrap">
            <table class="vars">
              <thead>
                <tr>
                  <th>Variable</th>
                  {showBest ? <th class="r">{metric} · best (epoch {bestE! + 1})</th> : null}
                  <th class="r">{metric} · {showBest ? 'latest' : 'at'} {lastE !== null ? `(epoch ${lastE + 1})` : ''}</th>
                  <th>Trend</th>
                </tr>
              </thead>
              <tbody>
                {cols.map((c) => {
                  const short = shortName(c.name);
                  return (
                    <tr key={c.column}>
                      <td class="vn" title={c.column}>{short ? <b>{short}</b> : null}{c.name}</td>
                      {showBest ? <td class="r num">{sig(toNum(bestRow![c.column]))}</td> : null}
                      <td class="r num">{sig(last ? toNum(last[c.column]) : null)}</td>
                      <td><Spark values={rows.map((r) => toNum(r[c.column]))}
                        label={`${c.name} over ${rows.length} epochs`} /></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>
      <div class="panel col">
        <p class="small muted" style={{ margin: 0 }}>Scorecards against ERA5 and truth / prediction maps need the
          studio's <code>scores</code> and <code>render</code> verbs, which HPC doesn't provide yet. Meanwhile, from a
          terminal:</p>
        <Cli always cmd={`credit metrics -c ${shq(config)} --netcdf ${shq(`${x.saveLoc ?? '.'}/forecasts`)}`} />
        <Cli always cmd={`credit plot -c ${shq(config)} --field 2m_temperature --level 0 --denorm`} />
      </div>
    </>
  );
}
