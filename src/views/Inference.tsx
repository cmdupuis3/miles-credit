// Inference (DESIGN §5.8): the experiment's rollouts — which checkpoint each used, how far it got, what it wrote — and
// the picked one's state, cards and log (the same Monitor the Training tab uses).

import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import type { Outputs, RunSnapshot } from '../api/types.gen';
import { ErrorNote, Pill } from '../components/ui';
import { runLabel, toneOf, type Experiment } from '../lib/experiments';
import { bytes, dateTime, pct, relTo } from '../lib/format';
import { openLaunch } from '../state/launch';
import { pickRun, selectedRun } from '../state/store';
import { Monitor } from './Monitor';

export function rolloutRuns(x: Experiment): RunSnapshot[] {
  return x.runs.filter((r) => r.kind === 'rollout' || r.kind === 'realtime');
}

function checkpointOf(r: RunSnapshot): string {
  const p = r.rollout;
  if (!p) return '—';
  if (p.checkpoint_epoch !== null && p.checkpoint_epoch !== undefined) return `epoch ${p.checkpoint_epoch + 1}`;
  if (p.checkpoint) return p.checkpoint.split('/').pop() ?? p.checkpoint;
  return '—';
}

function Progress({ r }: { r: RunSnapshot }) {
  const p = r.rollout;
  if (!p || p.inits_done === null || p.inits_done === undefined) return <span class="faint">—</span>;
  const total = p.inits_total ?? null;
  return (
    <span class="col" style={{ gap: '2px' }}>
      <span class="num">{p.inits_done}{total ? ` / ${total}` : ''} inits</span>
      {total ? <span class="bar" aria-hidden="true"><i style={{ width: `${pct(p.inits_done, total)}%` }} /></span>
        : null}
    </span>
  );
}

function Forecasts({ run }: { run: RunSnapshot }) {
  const [out, setOut] = useState<Outputs | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    setOut(null);
    api.outputs(run.run_id).then(setOut, setError);
  }, [run.run_id, run.state]);
  const files = out?.files.filter((f) => f.path.endsWith('.nc')) ?? [];
  if (error) return <ErrorNote error={error} />;
  if (!out || (!files.length && !out.forecast_dir)) return null;
  const total = files.reduce((n, f) => n + (f.size ?? 0), 0);
  return (
    <div class="panel">
      <details>
        <summary><b>Forecasts</b>
          <span class="muted"> · {files.length}{out.truncated ? '+' : ''} file{files.length === 1 ? '' : 's'}
            {total ? ` · ${bytes(total)}` : ''}</span></summary>
        {out.forecast_dir ? <p class="small">In <code>{out.forecast_dir}</code></p> : null}
        <div class="files" style={{ marginTop: '8px' }}>
          {files.slice(0, 200).map((f) => (
            <div key={f.path} style={{ display: 'contents' }}>
              <code>{relTo(f.path, out.forecast_dir)}</code>
              <span class="faint num">{bytes(f.size)}</span>
              <span class="faint">{f.mtime ? dateTime(Number(f.mtime)) : ''}</span>
            </div>
          ))}
        </div>
        {files.length > 200 ? <p class="small muted">and {files.length - 200} more</p> : null}
      </details>
    </div>
  );
}

export function Inference({ x }: { x: Experiment }) {
  const rolls = rolloutRuns(x);
  const sel = selectedRun(x);
  const run = rolls.find((r) => r.run_id === sel.run_id) ?? rolls[0] ?? null;
  const trained = x.train?.state === 'completed';
  if (!run) {
    return (
      <div class="empty">
        <b>No rollout yet.</b>
        <span>A rollout runs the trained model forward from initial conditions and writes forecasts.
          {!trained && x.train ? ' Training hasn’t finished: a rollout now uses its latest checkpoint.' : ''}</span>
        <button type="button" class="btn primary" onClick={() => openLaunch({ key: x.key, kind: 'rollout' })}>
          Roll out…</button>
      </div>
    );
  }
  return (
    <>
      <div class="panel" data-guide="panel:rollouts">
        <div class="panel-h">
          <h2>Rollouts</h2>
          <button type="button" class="btn small primary" onClick={() => openLaunch({ key: x.key, kind: 'rollout' })}>
            Roll out…</button>
        </div>
        <div class="tbl-wrap">
          <table>
            <thead><tr><th>Started</th><th>State</th><th>Progress</th><th>Checkpoint</th></tr></thead>
            <tbody>
              {rolls.map((r) => (
                <tr key={r.run_id} class={`click${r.run_id === run.run_id ? ' sel' : ''}`} tabIndex={0}
                  aria-selected={r.run_id === run.run_id} title={r.run_id}
                  onClick={() => pickRun(x, r.run_id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      pickRun(x, r.run_id);
                    }
                  }}>
                  <td class="nowrap">{dateTime(r.created)}</td>
                  <td><Pill tone={toneOf(r.state)} title={r.detail}>{runLabel(r)}</Pill></td>
                  <td><Progress r={r} /></td>
                  <td>{checkpointOf(r)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
      <Monitor key={run.run_id} x={x} run={run} />
      <Forecasts run={run} />
    </>
  );
}
