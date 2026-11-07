// Monitor (DESIGN §5.5): what's going on and what to do next, the cards, the loss chart, per-variable metrics, the job
// chain, the live log, and how fresh all of it is.

import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import type { Diagnosis, JobView, RunSnapshot } from '../api/types.gen';
import { ConnectDialog } from '../components/ConnectDialog';
import { Cli, ErrorNote, StaleBadge } from '../components/ui';
import type { Experiment } from '../lib/experiments';
import {
  ago, clockTime, duration, hm, parseHms, parseTime, pct, shq, sig, toNum, utcTime,
} from '../lib/format';
import type { VarColumn } from '../lib/metrics';
import { navigate } from '../lib/router';
import { useRunFeed, type RunFeed } from '../state/feed';
import { hosts, now } from '../state/store';
import { CancelDialog, ResumeDialog } from './monitor/Actions';
import { useEpochRows, useLiveProgress, useProgressPoints, useVarRows, type LiveProgress } from './monitor/data';
import { LiveLog } from './monitor/LiveLog';
import { LossPanel, type ChartMode } from './monitor/LossPanel';
import { VarPanel } from './monitor/VarPanel';

const LIVE_STATES = ['running', 'queued', 'planned', 'unknown'];

function clusterOf(run: RunSnapshot): string {
  return String(run.target?.cluster ?? run.host);
}

function resumeCli(run: RunSnapshot, chain: number | null): string {
  const cfg = run.run_dir ? `${run.run_dir}/config.yml` : run.config ?? 'config.yml';
  return `credit submit --cluster ${shq(clusterOf(run))} -c ${shq(cfg)} --reload` + (chain ? ` --chain ${chain}` : '');
}

function cancelCli(run: RunSnapshot): string | null {
  const ids = run.jobs.filter((j) => ['queued', 'held', 'running', 'unknown'].includes(j.state)).map((j) => shq(j.job_id));
  if (!ids.length) return null;
  const s = String(run.target?.scheduler ?? 'pbs');
  return s === 'slurm' ? `scancel ${ids.join(' ')}` : s === 'local' ? null : `qdel ${ids.join(' ')}`;
}

function cap(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** "jobs 3–6" */
function range(nums: number[]): string {
  if (!nums.length) return '';
  const a = Math.min(...nums);
  const b = Math.max(...nums);
  return a === b ? `job ${a}` : `jobs ${a}–${b}`;
}

// ---------------------------------------------------------------------------
// State banner
// ---------------------------------------------------------------------------

function Banner({ run, x }: { run: RunSnapshot; x: Experiment }) {
  const [dialog, setDialog] = useState<'resume' | 'cancel' | null>(null);
  const [diag, setDiag] = useState<Diagnosis | null>(null);
  const [diagErr, setDiagErr] = useState<unknown>(null);
  const [why, setWhy] = useState(run.state === 'failed');

  useEffect(() => {
    if (!why || diag) return;
    api.diagnosis(run.run_id).then(setDiag, setDiagErr);
  }, [why, run.run_id]);
  useEffect(() => {
    setDiag(null);
    setWhy(run.state === 'failed');
  }, [run.run_id, run.state]);

  const per = run.epochs_per_job;
  const done = toNum(run.latest_epoch?.epoch);
  const left = run.epochs_total && done !== null ? Math.max(0, run.epochs_total - (done + 1)) : null;
  const chain = left !== null && per ? Math.max(1, Math.ceil(left / per)) : null;
  const ckpt = run.last_checkpoint?.epoch ?? null;
  const train = run.kind === 'train';
  const dialogs = (
    <>
      {dialog === 'resume' ? <ResumeDialog run={run} onClose={() => setDialog(null)} /> : null}
      {dialog === 'cancel' ? <CancelDialog run={run} onClose={() => setDialog(null)} /> : null}
    </>
  );
  const resumeBtn = train ? (
    <button type="button" class="btn primary" data-guide="button:resume" onClick={() => setDialog('resume')}>
      {ckpt !== null ? `Resume after epoch ${ckpt + 1}` : 'Resume'}
    </button>
  ) : null;

  if (run.state === 'running') {
    // Running: the cards say it all (DESIGN §5.5); cancelling stays one deliberate step away.
    return run.jobs.length ? (
      <div class="row" style={{ justifyContent: 'flex-end', marginBottom: '-8px' }}>
        <button type="button" class="btn small ghost" data-guide="button:cancel" onClick={() => setDialog('cancel')}>Cancel run…</button>
        {dialogs}
      </div>
    ) : null;
  }

  if (run.state === 'queued' || run.state === 'planned') {
    const held = run.jobs.filter((j) => j.state === 'held').map((j) => j.index);
    const q = run.jobs.find((j) => j.state === 'queued');
    return (
      <div class="banner info" role="status">
        <div class="bx">
          <span class="lead">{q ? `Job ${q.index} of ${run.jobs.length} is waiting in the ${String(run.target?.queue ??
            clusterOf(run))} queue` : run.detail}
            {q?.estimated_start ? ` · est. start ${utcTime(q.estimated_start, now.value)}` : ''}
            {held.length ? ` · ${range(held)} held (afterok)` : ''}</span>
          {q?.comment ? <span class="detail muted">Scheduler: {q.comment}</span> : null}
          <div class="acts">
            <button type="button" class="btn" onClick={() => navigate({ view: 'exp', key: x.key, tab: 'launch' })}>
              Change resources</button>
            <button type="button" class="btn" data-guide="button:cancel" onClick={() => setDialog('cancel')}>Cancel chain…</button>
            <Cli cmd={cancelCli(run)} />
          </div>
        </div>
        {dialogs}
      </div>
    );
  }

  if (run.state === 'stopped' || run.state === 'failed' || run.state === 'cancelled') {
    const tone = run.state === 'cancelled' ? 'info' : 'err';
    const removed = run.jobs.filter((j) => j.state === 'gone').map((j) => j.index);
    const focus = [...run.jobs].reverse().find((j) => j.state === 'finished') ?? null;
    const lead = cap(run.state === 'failed' && diag ? diag.summary : run.detail);
    return (
      <div class={`banner ${tone}`} role="status">
        <div class="bx">
          <span class="lead">{lead}</span>
          {run.state === 'failed' && diag ? <span class="detail">{run.detail}</span> : null}
          {run.state === 'stopped' && run.stop_reason === 'walltime' && focus ? (
            <span class="detail">{focus.comment ?? `Job ${focus.index} used its walltime (${focus.walltime_limit ?? '?'})`}.
              {per ? ` Each job runs ${per} epochs; lower trainer.num_epoch or raise the walltime so one fits.` : ''}
              {removed.length ? ` ${cap(range(removed))} never started (afterok).` : ''}</span>
          ) : null}
          {why && diag ? (
            <div class="col">
              {diag.findings.map((f, i) => (
                <div class={`fmsg ${f.severity === 'error' ? 'e' : f.severity === 'warning' ? 'w' : 'i'}`} key={i}>
                  <span class="t"><b>{f.where}</b>: {f.message}</span>
                  {f.fix ? <span>{f.fix}</span> : null}
                </div>
              ))}
              {diag.traceback_tail ? (
                <details open={run.state === 'failed'}>
                  <summary>Traceback (from the log)</summary>
                  <pre class="tb">{diag.traceback_tail}</pre>
                </details>
              ) : null}
            </div>
          ) : null}
          {why ? <ErrorNote error={diagErr} /> : null}
          <div class="acts">
            {resumeBtn}
            {run.state === 'failed' ? (
              <a class="btn" href="#log" onClick={(e) => {
                e.preventDefault();
                document.getElementById('log')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
              }}>Show log</a>
            ) : null}
            {run.state !== 'failed' ? (
              <button type="button" class="btn" aria-expanded={why} onClick={() => setWhy(!why)}>
                {why ? 'Hide details' : 'Why?'}</button>
            ) : null}
            {train ? <Cli cmd={resumeCli(run, chain)} /> : null}
          </div>
        </div>
        {dialogs}
      </div>
    );
  }

  if (run.state === 'completed') {
    const best = run.best;
    const bestE = toNum(best?.epoch);
    return (
      <div class="banner ok" role="status">
        <div class="bx">
          <span class="lead">{train ? `Training finished${bestE !== null ? `; best ${String(best?.metric ??
            'validation loss')} ${sig(best?.value)} at epoch ${bestE + 1}` : ''}.` : `${run.detail}.`}</span>
          <div class="acts">
            {train ? (
              <button type="button" class="btn primary"
                onClick={() => navigate({ view: 'exp', key: x.key, tab: 'launch' })}>Roll out</button>
            ) : (
              <button type="button" class="btn primary"
                onClick={() => navigate({ view: 'exp', key: x.key, tab: 'results' })}>Results</button>
            )}
            {train && run.config ? <Cli cmd={`credit submit --cluster ${shq(clusterOf(run))} -c ${shq(run.config)} --mode rollout`} /> : null}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div class="banner info" role="status">
      <div class="bx">
        <span class="lead">{run.detail || 'State unknown'}</span>
        <span class="detail muted">The scheduler and the run's files don't say yet. Sync, or check the log.</span>
        <Cli cmd={run.cli} />
      </div>
    </div>
  );
}

const FLAG_TEXT: Record<string, string> = {
  stalled: 'No progress for a while, though the job is running.',
  lost: 'The job is gone, with no exit marker.',
  nan: 'The loss is NaN.',
  diverging: 'The loss is rising.',
  walltime_risk: 'This job will hit its walltime before its epochs finish.',
};

function Health({ run }: { run: RunSnapshot }) {
  const flags = run.health.filter((h) => h !== 'ok');
  if (!flags.length && !run.health_notes.length) return null;
  return (
    <div class="health" role="status">
      {flags.map((f) => (
        <div class="flag" key={f}><b>{f}</b><span>{FLAG_TEXT[f] ?? ''}</span></div>
      ))}
      {run.health_notes.map((n, i) => <div class="flag" key={`n${i}`}><span>{n}</span></div>)}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Cards
// ---------------------------------------------------------------------------

function currentJob(run: RunSnapshot): JobView | null {
  return run.jobs.find((j) => j.state === 'running')
    ?? [...run.jobs].reverse().find((j) => j.started_at || j.exec_host || j.state === 'finished')
    ?? run.jobs.find((j) => j.state === 'queued') ?? null;
}

function Kpis({ run, rows, live }: { run: RunSnapshot; rows: Record<string, unknown>[]; live: LiveProgress | null }) {
  const total = run.epochs_total;
  const lastIdx = toNum(run.latest_epoch?.epoch);
  const doneCsv = lastIdx === null ? 0 : lastIdx + 1;
  const done = Math.max(doneCsv, run.state === 'running' && live?.epoch !== null && live ? live.epoch! : 0);
  const last = rows[rows.length - 1];
  const prev = rows[rows.length - 2];
  const vl = toNum(last?.valid_loss ?? run.latest_epoch?.valid_loss);
  const pvl = toNum(prev?.valid_loss);
  const change = vl !== null && pvl ? (100 * (vl - pvl)) / pvl : null;
  const job = currentJob(run);
  const used = parseHms(job?.walltime_used);
  const limit = parseHms(job?.walltime_limit);
  const running = run.state === 'running';
  const b = live?.batch ?? null;
  const bs = live?.batches ?? null;
  const p = b !== null && bs ? pct(b, bs) : null;
  const eta = live?.etaS ?? null;
  const fresh = live?.at ? (now.value - live.at) / 1000 : null;
  return (
    <div class="kpis">
      <div class="kpi">
        <span class="eyebrow">Epoch</span>
        <span class="v">{done}<small> / {total ?? '?'}</small></span>
        {total ? <div class="bar"><i style={{ width: `${pct(done, total)}%` }} /></div> : null}
        <span class="d">{run.epochs_per_job ? `${run.epochs_per_job} epochs per job` : '—'}</span>
      </div>
      <div class="kpi">
        <span class="eyebrow">Validation loss</span>
        <span class={`v${vl === null ? ' na' : ''}`}>{sig(vl)}</span>
        <span class={`d${change !== null ? (change <= 0 ? ' good' : ' bad') : ''}`}>
          {change !== null ? `${change <= 0 ? '▼' : '▲'} ${Math.abs(change).toFixed(1)}% vs epoch ${doneCsv - 1}` :
            lastIdx !== null ? `epoch ${doneCsv}` : 'after the first epoch'}
        </span>
      </div>
      <div class="kpi">
        <span class="eyebrow">Job</span>
        <span class="v">{job ? job.index : '—'}<small> / {run.jobs.length || '?'}</small></span>
        <span class="d">{used !== null ? `walltime ${hm(used)}${limit ? ` of ${hm(limit)}` : ''}` :
          job?.state === 'queued' ? 'waiting in the queue' : limit ? `limit ${hm(limit)}` : '—'}</span>
        {used !== null && limit ? <div class="bar"><i style={{ width: `${pct(used, limit)}%` }} /></div> : null}
      </div>
      <div class="kpi">
        <span class="eyebrow">{running && live?.epoch !== null && live ? `Epoch ${live.epoch! + 1} in progress` :
          'Epoch in progress'}</span>
        <span class={`v${p === null || !running ? ' na' : ''}`}>{running && p !== null ? Math.floor(p) : '—'}
          {running && p !== null ? <small>%</small> : null}</span>
        {running && p !== null ? <div class="bar"><i style={{ width: `${p}%` }} /></div> : null}
        <span class="d">{running && b !== null && bs ? `${b} / ${bs} batches` : running ? 'no progress reported yet' :
          'not running'}{running && eta !== null && (fresh === null || fresh < 60) && !run.stale
            ? ` · about ${duration(eta)} left` : ''}
          {running && fresh !== null && fresh > 30 ? ` · last update ${duration(fresh)} ago` : ''}</span>
      </div>
    </div>
  );
}

/** Cards for preprocess and rollout runs, which have no epochs. */
function RunCards({ run, live }: { run: RunSnapshot; live: LiveProgress | null }) {
  const job = currentJob(run);
  const used = parseHms(job?.walltime_used);
  const limit = parseHms(job?.walltime_limit);
  const started = parseTime(job?.started_at ?? null);
  return (
    <div class="kpis">
      <div class="kpi"><span class="eyebrow">Kind</span><span class="v">{run.kind}</span>
        <span class="d">{run.detail}</span></div>
      <div class="kpi"><span class="eyebrow">Job</span>
        <span class="v">{job ? job.index : '—'}<small> / {run.jobs.length || '?'}</small></span>
        <span class="d">{used !== null ? `walltime ${hm(used)}${limit ? ` of ${hm(limit)}` : ''}` : '—'}</span></div>
      <div class="kpi"><span class="eyebrow">Steps</span>
        <span class="v">{live?.batch ?? '—'}{live?.batches ? <small> / {live.batches}</small> : null}</span>
        <span class="d">{live?.at ? `updated ${ago(live.at, now.value)}` : 'no progress reported'}</span></div>
      <div class="kpi"><span class="eyebrow">Started</span>
        <span class="v">{started ? clockTime(started, false) : '—'}</span>
        <span class="d">{started ? ago(started, now.value) : run.state}</span></div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Job chain
// ---------------------------------------------------------------------------

function jobTile(j: JobView, run: RunSnapshot, earlierFailed: boolean): { cls: string; text: string } {
  switch (j.state) {
    case 'running':
      return { cls: 'run', text: `running ${hm(parseHms(j.walltime_used))}` };
    case 'queued':
      return { cls: 'queue', text: j.estimated_start ? `queued · ${utcTime(j.estimated_start)}` : 'queued' };
    case 'held':
      return { cls: 'held', text: 'held · afterok' };
    case 'finished': {
      const wall = /walltime/i.test(j.comment ?? '') || (run.stop_reason === 'walltime' && j.exit_status === 271);
      if (wall) return { cls: 'fail', text: 'walltime' };
      if (j.signal) return { cls: 'fail', text: `signal ${j.signal}` };
      if (j.exit_status === 0) return { cls: 'done', text: 'exit 0' };
      return { cls: 'fail', text: j.exit_status !== null ? `exit ${j.exit_status}` : 'finished' };
    }
    case 'gone':
      return earlierFailed ? { cls: 'cancel', text: 'removed' } : { cls: 'gone', text: 'gone' };
    default:
      return { cls: '', text: j.raw_state ?? 'unknown' };
  }
}

function JobChain({ run }: { run: RunSnapshot }) {
  if (!run.jobs.length) return null;
  const cur = currentJob(run);
  let failed = false;
  const n = run.jobs.length;
  return (
    <div class="panel" data-guide="panel:jobs">
      <div class="panel-h">
        <h2>Job chain</h2>
        <span class="src">{n} job{n === 1 ? '' : 's'}
          {run.epochs_total && run.epochs_per_job ? ` = ${run.epochs_total} epochs ÷ ${run.epochs_per_job} per job` : ''}
          {' '}· from the run's ledger in <code>save_loc</code></span>
      </div>
      <div class="chain-wrap">
        <ol class="chain" style={{ minWidth: `${Math.min(n, 12) * 86}px`, listStyle: 'none', margin: 0, padding: 0 }}>
          {run.jobs.map((j) => {
            const t = jobTile(j, run, failed);
            if (t.cls === 'fail') failed = true;
            return (
              <li key={j.job_id} class={`job ${t.cls}${cur?.job_id === j.job_id ? ' cur' : ''}`}
                aria-current={cur?.job_id === j.job_id ? 'step' : undefined}
                title={[j.job_id, j.exec_host, j.comment].filter(Boolean).join(' · ')}>
                <b>Job {j.index}</b>
                <span>{j.job_id.split('.')[0]}</span>
                <span>{t.text}</span>
              </li>
            );
          })}
        </ol>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Freshness
// ---------------------------------------------------------------------------

function Freshness({ run, feed, live }: { run: RunSnapshot; feed: RunFeed; live: boolean }) {
  const [connect, setConnect] = useState<string | null>(null);
  const h = hosts.value.find((x) => x.host === run.host);
  const asOf = parseTime(run.as_of);
  const st = feed.status.value;
  const lastEv = feed.lastEventAt.value;
  const needsLogin = h?.state === 'needs_login';
  const down = h?.state === 'unreachable';
  if (run.stale || needsLogin || down) {
    return (
      <div class="fresh">
        <StaleBadge>stale</StaleBadge>
        <span>cached {asOf ? ago(asOf, now.value) : 'never'}</span>
        <span>· {needsLogin ? 'needs login' : down ? `${run.host} unreachable${h?.detail ? ` (${h.detail})` : ''}`
          : 'the last sync failed'}</span>
        {needsLogin && h?.transport === 'inproc' ? (
          <button type="button" class="btn small primary" onClick={() => setConnect(run.host)}>Connect</button>
        ) : null}
        {needsLogin && h?.transport !== 'inproc' && h?.login_command ? <Cli cmd={h.login_command} /> : null}
        {connect ? <ConnectDialog host={connect} onClose={() => setConnect(null)} /> : null}
      </div>
    );
  }
  return (
    <div class="fresh">
      <span>as of {asOf ? clockTime(asOf) : '—'}</span>
      {live ? (
        <>
          <span class={`live-dot${st === 'open' ? '' : ' off'}`} aria-hidden="true" />
          <span>{st === 'open' ? 'live' : 'reconnecting'}
            {lastEv ? ` · last point ${ago(lastEv, now.value)}` : ''}</span>
        </>
      ) : <span>· {run.state}, nothing more will change</span>}
      <span class="right"><Cli cmd={run.cli} /></span>
    </div>
  );
}

// ---------------------------------------------------------------------------

export function Monitor({ x, run }: { x: Experiment; run: RunSnapshot }) {
  const live = LIVE_STATES.includes(run.state);
  const feed = useRunFeed(run.run_id, live);
  const progress = useLiveProgress(run, feed);
  const epochs = useEpochRows(run, feed);
  const points = useProgressPoints(run, feed);
  const vars = useVarRows(run, feed);
  const [mode, setMode] = useState<ChartMode>('loss');
  const [varSel, setVarSel] = useState<VarColumn | null>(null);
  const varCol = varSel ?? vars.cols[0] ?? null;
  const train = run.kind === 'train';
  return (
    <>
      {x.approvals.length ? (
        <div class="banner warn">
          <div class="bx">
            <span class="lead">{x.approvals.length === 1 ? 'An approval is waiting for this experiment.' :
              `${x.approvals.length} approvals are waiting for this experiment.`}</span>
            <span class="detail">{x.approvals.map((a) => `${a.summary.title ?? a.action} (asked by ${a.requested_by ??
              'an MCP client'})`).join(' · ')}</span>
            <div class="acts"><a class="btn" href="#approvals">Review</a></div>
          </div>
        </div>
      ) : null}
      <Banner run={run} x={x} />
      <Health run={run} />
      {train ? <Kpis run={run} rows={epochs.rows} live={progress} /> : <RunCards run={run} live={progress} />}
      {train ? (
        <div class="grid2">
          <LossPanel run={run} rows={epochs.rows} rowsError={epochs.error} points={points} mode={mode}
            setMode={setMode} varCol={varCol} varRows={vars.rows} />
          <VarPanel run={run} data={vars} selected={mode === 'rmse' ? varCol?.column ?? null : null}
            onSelect={(c) => {
              setVarSel(c);
              setMode('rmse');
            }} />
        </div>
      ) : null}
      <JobChain run={run} />
      <LiveLog run={run} feed={feed} anchor="log" />
      <Freshness run={run} feed={feed} live={live} />
    </>
  );
}
