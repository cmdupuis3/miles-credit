// Results (DESIGN §5.8). The quick-look maps need the remote `render` verb and the scorecard needs a `scores` verb;
// neither exists yet (gaps 4 and 5). Until then: what the rollouts wrote, how to start one, and the CLI that makes the
// plots and scores.

import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import type { Outputs, RunSnapshot } from '../api/types.gen';
import { Cli, ErrorNote } from '../components/ui';
import { runLabel, type Experiment } from '../lib/experiments';
import { bytes, dateTime, relTo, shq } from '../lib/format';
import { navigate } from '../lib/router';

export function Results({ x }: { x: Experiment; run: RunSnapshot }) {
  const rollouts = x.runs.filter((r) => r.kind === 'rollout' || r.kind === 'realtime');
  const latest = rollouts[0] ?? null;
  const [out, setOut] = useState<Outputs | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    if (!latest) return;
    api.outputs(latest.run_id).then(setOut, setError);
  }, [latest?.run_id]);
  const config = x.config ?? 'config.yml';
  const cluster = String(latest?.target?.cluster ?? x.focus.target?.cluster ?? x.host);
  const forecasts = out?.files.filter((f) => f.path.endsWith('.nc')) ?? [];
  return (
    <>
      {!latest ? (
        <div class="banner info">
          <div class="bx">
            <span class="lead">No rollout yet.</span>
            <span class="detail">A rollout runs the trained model forward from validation initial conditions and
              writes forecasts. Plots and scores are made from those.</span>
            <div class="acts">
              <button type="button" class="btn primary"
                onClick={() => navigate({ view: 'exp', key: x.key, tab: 'launch' })}>Set up rollout</button>
              <Cli cmd={`credit submit --cluster ${shq(cluster)} -c ${shq(config)} --mode rollout`} />
            </div>
          </div>
        </div>
      ) : (
        <div class="panel" data-guide="panel:rollouts">
          <div class="panel-h">
            <h2>Rollouts</h2>
            <span class="src">{rollouts.length} run{rollouts.length === 1 ? '' : 's'}</span>
          </div>
          <table>
            <thead><tr><th>Run</th><th>State</th><th>Started</th></tr></thead>
            <tbody>
              {rollouts.map((r) => (
                <tr key={r.run_id}><td><code>{r.run_id}</code></td><td>{runLabel(r)} · {r.detail}</td>
                  <td>{dateTime(r.created)}</td></tr>
              ))}
            </tbody>
          </table>
          <ErrorNote error={error} />
          {out?.forecast_dir ? <p class="small">Forecasts in <code>{out.forecast_dir}</code></p> : null}
          {forecasts.length ? (
            <div class="files" style={{ marginTop: '8px' }}>
              {forecasts.slice(0, 40).map((f) => (
                <div key={f.path} style={{ display: 'contents' }}>
                  <code>{relTo(f.path, out?.forecast_dir ?? x.saveLoc)}</code>
                  <span class="faint num">{bytes(f.size)}</span>
                  <span class="faint">{f.mtime ? dateTime(Number(f.mtime)) : ''}</span>
                </div>
              ))}
            </div>
          ) : null}
          {forecasts.length > 40 ? <p class="small muted">and {forecasts.length - 40} more</p> : null}
        </div>
      )}
      <div class="grid-even">
        <div class="panel col">
          <h2>Quick look</h2>
          <p class="small muted">Truth, prediction and difference maps for a validation sample need the studio's
            <code> render</code> verb, which HPC doesn't provide yet. Make them with:</p>
          <Cli cmd={`credit plot -c ${shq(config)} --field 2m_temperature --level 0 --denorm`} />
          <Cli cmd={`credit plot -c ${shq(config)} --field geopotential --level 500 --denorm`} />
        </div>
        <div class="panel col">
          <h2>Scorecard</h2>
          <p class="small muted">WeatherBench2-style scores appear here once the studio can read
            <code> credit metrics</code> output. Score a rollout with:</p>
          <Cli cmd={`credit metrics -c ${shq(config)} --netcdf ${shq(out?.forecast_dir ?? `${x.saveLoc ?? '.'}/forecasts`)}`} />
        </div>
      </div>
    </>
  );
}
