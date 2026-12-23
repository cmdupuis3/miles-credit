// Monitor (DESIGN §5.5): signal on the surface, provenance one hover away. From the top: a freshness warning (only
// when the numbers may be old), a banner (only when something needs the person), three cards (epoch, validation loss,
// the job and its chain), the loss chart full width, per-variable metrics, and the log. A train run with no epochs
// yet is just its banner and its log.

import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import type { Approval, Diagnosis, Finding, JobView, RunSnapshot } from '../api/types.gen';
import { ConnectDialog } from '../components/ConnectDialog';
import { Cli, ErrorNote, StaleBadge } from '../components/ui';
import type { Experiment } from '../lib/experiments';
import {
  ago, amount, clockTime, duration, hm, parseTime, pct, sig, toNum, utcTime,
} from '../lib/format';
import { epochOf, type VarColumn } from '../lib/metrics';
import { editConfigField } from '../state/configFocus';
import { useRunFeed, type RunFeed } from '../state/feed';
import { openLaunch } from '../state/launch';
import { hosts, now } from '../state/store';
import '../styles/monitor.css';
import { ResumeDialog } from './monitor/Actions';
import {
  lossTrend, runTimeLeft, useEpochRows, useLiveProgress, useProgressPoints, useVarRows, type LiveProgress,
} from './monitor/data';
import { LiveLog } from './monitor/LiveLog';
import { LossPanel, type ChartMode } from './monitor/LossPanel';
import { VarPanel } from './monitor/VarPanel';

const LIVE_STATES = ['running', 'queued', 'planned', 'unknown'];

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

/** "a, b and c" */
function listJoin(parts: string[]): string {
  return parts.length < 2 ? parts.join('') : `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]!}`;
}

// ---------------------------------------------------------------------------
// Approvals: one line
// ---------------------------------------------------------------------------

const KIND_PHRASE: Record<string, string> = {
  train: 'a training run', rollout: 'a rollout', preprocess: 'a preprocessing run', realtime: 'a realtime run',
};

const ACTION_PHRASE: Record<Approval['action'], string> = {
  start_run: 'a run', cancel_run: 'a cancel', adopt_run: 'adopting a run', edit_config: 'a config edit',
  create_config: 'a new config', copy_template: 'a config from a template', convert_config: 'a config conversion',
};

/** "a resume (~192 GPU-h)", "a config edit". */
function approvalPhrase(a: Approval): string {
  if (a.action !== 'start_run') return ACTION_PHRASE[a.action] ?? a.action.replace(/_/g, ' ');
  const plan = a.summary?.plan ?? null;
  const gpu = toNum(a.summary?.gpu_hours ?? plan?.gpu_hours_estimate ?? null);
  const what = plan?.parent_run_id ? 'a resume' : (plan ? KIND_PHRASE[plan.kind] : null) ?? 'a run';
  return gpu !== null && Number.isFinite(gpu) ? `${what} (~${amount(gpu)} GPU-h)` : what;
}

function requester(list: Approval[]): string {
  const names = [...new Set(list.map((a) => a.requested_by ?? 'mcp'))];
  if (names.length !== 1) return 'MCP clients';
  const n = names[0]!;
  return /claude/i.test(n) ? 'Claude' : n === 'mcp' ? 'An MCP client' : n;
}

function ApprovalLine({ list }: { list: Approval[] }) {
  if (!list.length) return null;
  const who = requester(list);
  const phrases = list.map(approvalPhrase);
  return (
    <div class="banner warn" role="status">
      <div class="bx mon-oneline">
        <span class="lead">{list.length === 1 ? `${who} asked for ${phrases[0]!}.` :
          `${who} asked for ${list.length} things: ${listJoin(phrases)}.`}</span>
        <a class="btn small" href="#approvals">Review</a>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// State banner: only when something needs the person
// ---------------------------------------------------------------------------

/** The diagnosis gains `config_key` (the setting a fix changes, e.g. trainer.train_batch_size). */
type KeyedFinding = Finding & { config_key?: string | null };

function Banner({ run, x }: { run: RunSnapshot; x: Experiment }) {
  const [resume, setResume] = useState(false);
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

  const ckpt = run.last_checkpoint?.epoch ?? null;
  const train = run.kind === 'train';
  const dialogs = resume ? <ResumeDialog run={run} onClose={() => setResume(false)} /> : null;
  const resumeBtn = (primary: boolean) => (train ? (
    <button type="button" class={`btn${primary ? ' primary' : ''}`} data-guide="button:resume"
      onClick={() => setResume(true)}>
      {ckpt !== null ? `Resume after epoch ${ckpt + 1}` : 'Resume'}
    </button>
  ) : null);

  // Running: the cards say it all; Cancel is in the experiment header.
  if (run.state === 'running') return null;

  if (run.state === 'queued' || run.state === 'planned') {
    const held = run.jobs.filter((j) => j.state === 'held').map((j) => j.index);
    const q = run.jobs.find((j) => j.state === 'queued');
    return (
      <div class="banner info" role="status">
        <div class="bx">
          <span class="lead">{q ? `Job ${q.index} of ${run.jobs.length} is waiting in the ${String(run.target?.queue ??
            run.target?.cluster ?? run.host)} queue` : run.detail}
            {q?.estimated_start ? ` · est. start ${utcTime(q.estimated_start, now.value)}` : ''}
            {held.length ? ` · ${range(held)} held` : ''}</span>
          {q?.comment ? <span class="detail muted">Scheduler: {q.comment}</span> : null}
          <div class="acts">
            <button type="button" class="btn" onClick={() => openLaunch({ key: x.key, kind: run.kind })}>
              Change resources</button>
            <Cli cmd={run.cli_actions.cancel} />
          </div>
        </div>
      </div>
    );
  }

  if (run.state === 'stopped' || run.state === 'failed' || run.state === 'cancelled') {
    const failed = run.state === 'failed';
    const tone = run.state === 'cancelled' ? 'info' : 'err';
    // Only what explains this run: info findings (how an afterok chain works, …) stay out.
    const all = (diag?.findings ?? []) as KeyedFinding[];
    const top = all.find((f) => f.severity === 'error') ?? all[0] ?? null;
    const topInLead = failed && diag !== null && top !== null && diag.summary.includes(top.message);
    const shown = all.filter((f) => f.severity !== 'info' && !(topInLead && f === top));
    const fixKey = all.find((f) => f.severity === 'error' && f.config_key)?.config_key ?? null;
    const lead = cap(failed && diag ? diag.summary : run.detail);
    const focus = [...run.jobs].reverse().find((j) => j.state === 'finished') ?? null;
    const walltime = run.state === 'stopped' && run.stop_reason === 'walltime';
    const per = run.epochs_per_job;
    return (
      <div class={`banner ${tone}`} role="status">
        <div class="bx">
          <span class="lead">{lead}</span>
          {topInLead && top?.fix ? <span class="detail">{top.fix}</span> : null}
          {walltime ? (
            <span class="detail">{per ? `Each job runs ${per} epochs, more than fit in ${focus?.walltime_limit
              ? `its ${focus.walltime_limit}` : 'its'} walltime: lower ` : 'Lower '}<code>trainer.num_epoch</code> or
              raise the walltime so one job fits.</span>
          ) : null}
          {why && diag && (shown.length || diag.traceback_tail) ? (
            <div class="col">
              {shown.map((f, i) => (
                <div class={`fmsg ${f.severity === 'error' ? 'e' : 'w'}`} key={i}>
                  <span class="t"><b>{f.where}</b>: {f.message}</span>
                  {f.fix ? <span>{f.fix}</span> : null}
                </div>
              ))}
              {diag.traceback_tail ? (
                <details>
                  <summary>Traceback</summary>
                  <pre class="tb">{diag.traceback_tail}</pre>
                </details>
              ) : null}
            </div>
          ) : null}
          {why ? <ErrorNote error={diagErr} /> : null}
          <div class="acts">
            {fixKey ? (
              <button type="button" class="btn primary" title={`Open ${fixKey} in Setup`}
                onClick={() => editConfigField(x.key, fixKey)}>Edit {fixKey.split('.').pop()}</button>
            ) : null}
            {resumeBtn(!fixKey)}
            {failed ? (
              <a class="btn" href="#log" onClick={(e) => {
                e.preventDefault();
                document.getElementById('log')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
              }}>Show log</a>
            ) : (
              <button type="button" class="btn" aria-expanded={why} onClick={() => setWhy(!why)}>
                {why ? 'Hide details' : 'Why?'}</button>
            )}
            <Cli cmd={run.cli_actions.resume} />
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
        <div class="bx mon-oneline">
          <span class="lead">{train ? `Training finished${bestE !== null ? `; best ${String(best?.metric ??
            'validation loss')} ${sig(best?.value)} at epoch ${bestE + 1}` : ''}.` : `${run.detail}.`}</span>
          {train ? (
            <button type="button" class="btn primary"
              onClick={() => openLaunch({ key: x.key, kind: 'rollout' })}>Roll out…</button>
          ) : run.kind === 'preprocess' && !x.train ? (
            <button type="button" class="btn primary"
              onClick={() => openLaunch({ key: x.key, kind: 'train' })}>Start training…</button>
          ) : null}
          {train ? <Cli cmd={run.cli_actions.rollout} /> : null}
        </div>
      </div>
    );
  }

  return (
    <div class="banner info" role="status">
      <div class="bx">
        <span class="lead">{run.detail || 'State unknown'}</span>
        <span class="detail muted">The scheduler and the run's files don't say yet. Sync, or check the log.</span>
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

/** A job's state: `word` for the chain's summary ("2 done · 1 hit walltime · 3 removed"), `text` in full. */
function jobTile(j: JobView, earlierFailed: boolean): { cls: string; word: string; text: string } {
  switch (j.state) {
    case 'running':
      return { cls: 'run', word: 'running', text: `running ${hm(toNum(j.walltime_used_s))}` };
    case 'queued':
      return { cls: 'queue', word: 'queued', text: j.estimated_start ? `queued · est. ${utcTime(j.estimated_start)}`
        : 'queued' };
    case 'held':
      return { cls: 'held', word: 'held', text: 'held (afterok)' };
    case 'finished': {
      if (j.walltime_exceeded) return { cls: 'fail', word: 'hit walltime', text: 'hit its walltime' };
      if (j.signal) return { cls: 'fail', word: 'failed', text: `signal ${j.signal}` };
      if (j.exit_status === 0) return { cls: 'done', word: 'done', text: 'exit 0' };
      return { cls: 'fail', word: 'failed', text: j.exit_status !== null ? `exit ${j.exit_status}` : 'finished' };
    }
    case 'gone':
      return earlierFailed ? { cls: 'cancel', word: 'removed', text: 'removed (afterok)' }
        : { cls: 'gone', word: 'gone', text: 'gone' };
    default:
      return { cls: '', word: 'unknown', text: j.raw_state ?? 'unknown' };
  }
}

/** The job chain as one bar, a segment per job: its state in words beside it and in each segment's tooltip. */
function ChainBar({ run, cur }: { run: RunSnapshot; cur: JobView | null }) {
  let failed = false;
  const tiles = run.jobs.map((j) => {
    const t = jobTile(j, failed);
    if (t.cls === 'fail') failed = true;
    return { j, t };
  });
  const counts = new Map<string, number>();
  for (const { t } of tiles) counts.set(t.word, (counts.get(t.word) ?? 0) + 1);
  const summary = [...counts].map(([w, n]) => `${n} ${w}`).join(' · ');
  return (
    <>
      <ol class="mon-chain" aria-label={`Job chain: ${summary}`}>
        {tiles.map(({ j, t }) => {
          const isCur = cur?.job_id === j.job_id;
          const tip = [`Job ${j.index}`, j.job_id, t.text, j.end_cause, j.exec_host].filter(Boolean).join(' · ');
          return (
            <li key={j.job_id} class={`mon-seg ${t.cls}${isCur ? ' cur' : ''}`} title={tip}
              aria-current={isCur ? 'step' : undefined}><span class="sr-only">{tip}</span></li>
          );
        })}
      </ol>
      <span class="d">{summary}</span>
    </>
  );
}

function TrainCards({ run, rows, live }: { run: RunSnapshot; rows: Record<string, unknown>[]; live: LiveProgress | null }) {
  const total = run.epochs_total;
  const running = run.state === 'running';
  const lastRow = rows[rows.length - 1];
  const lastIdx = Math.max(toNum(run.latest_epoch?.epoch) ?? -1, lastRow ? epochOf(lastRow) ?? -1 : -1);
  const liveEpoch = running && live && live.epoch !== null ? live.epoch : null;
  const done = Math.max(lastIdx + 1, liveEpoch ?? 0);
  const b = live?.batch ?? null;
  const bs = live?.batches ?? null;
  const p = liveEpoch !== null && b !== null && bs ? pct(b, bs) : null;
  const fresh = live?.at ? (now.value - live.at) / 1000 : null;
  const eta = running && live?.etaS != null && (fresh === null || fresh < 60) && !run.stale ? live.etaS : null;
  const left = runTimeLeft(run, done, liveEpoch !== null ? live : null, eta);

  // Validation loss: latest, best, and the trend over the last epochs.
  const vals = rows.length ? rows.map((r) => toNum(r.valid_loss))
    : run.epoch_tail?.metric === 'valid_loss' ? run.epoch_tail.values.map(toNum) : [];
  const vl = toNum(lastRow?.valid_loss ?? run.latest_epoch?.valid_loss);
  const best = run.best;
  const bestV = best && (best.metric === undefined || best.metric === 'valid_loss') ? toNum(best.value) : null;
  const bestE = toNum(best?.epoch);
  const trend = lossTrend(vals, 5);

  const job = currentJob(run);
  const used = toNum(job?.walltime_used_s);
  const limit = toNum(job?.walltime_limit_s);
  return (
    <div class="kpis mon-kpis">
      <div class="kpi">
        <span class="eyebrow">Epoch</span>
        <span class="v">{done}<small> / {total ?? '?'}</small></span>
        {total ? <div class="bar" role="presentation"><i style={{ width: `${pct(done, total)}%` }} /></div> : null}
        {p !== null && liveEpoch !== null ? (
          <>
            <div class="bar mon-thin" role="presentation"><i style={{ width: `${p}%` }} /></div>
            <span class="d">epoch {liveEpoch + 1}: {Math.floor(p)}%{eta !== null ? ` · ~${duration(eta)} left` : ''}
              {fresh !== null && fresh > 30 ? ` · updated ${duration(fresh)} ago` : ''}</span>
          </>
        ) : null}
        {left ? <span class="d mon-left" title={left.basis}>~{duration(left.seconds)} left in the run</span> : null}
        {!running && run.epochs_per_job ? <span class="d">{run.epochs_per_job} epochs per job</span> : null}
      </div>
      <div class="kpi">
        <span class="eyebrow">Validation loss</span>
        <span class={`v${vl === null ? ' na' : ''}`}>{sig(vl)}</span>
        {bestV !== null && bestE !== null ? <span class="d">best {sig(bestV)} @ epoch {bestE + 1}</span> : null}
        {trend ? (
          <span class={`d${trend.dir === 'falling' ? ' good' : trend.dir === 'rising' ? ' bad' : ''}`}
            title={`A least-squares line through valid_loss over the last ${trend.n} epochs; a change within the ` +
              'epoch-to-epoch scatter counts as flat.'}>
            <span aria-hidden="true">{trend.dir === 'falling' ? '▼ ' : trend.dir === 'rising' ? '▲ ' : '→ '}</span>
            {trend.dir === 'flat' ? `flat over the last ${trend.n} epochs`
              : `${trend.dir} ${Math.abs(trend.pct).toFixed(1)}% over the last ${trend.n} epochs`}
          </span>
        ) : vl === null ? <span class="d">after the first epoch</span> : null}
      </div>
      <div class="kpi" data-guide="panel:jobs">
        <span class="eyebrow">Job</span>
        <span class="v">{job ? job.index : '—'}<small> / {run.jobs.length || '?'}</small></span>
        {used !== null && limit ? <div class="bar" role="presentation"><i style={{ width: `${pct(used, limit)}%` }} /></div>
          : null}
        <span class="d">{used !== null ? `walltime ${hm(used)}${limit ? ` of ${hm(limit)}` : ''}` :
          job?.state === 'queued' ? 'waiting in the queue' : limit ? `walltime limit ${hm(limit)}` : ''}</span>
        {run.jobs.length > 1 ? <ChainBar run={run} cur={job} /> : null}
      </div>
    </div>
  );
}

/** An init time as forecasters write it: "2020-07-08T00:00:00" → "2020-07-08 00Z". */
function initTime(iso: string): string {
  const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})/.exec(iso);
  return m ? `${m[1]} ${m[2]}${m[3] === '00' ? '' : `:${m[3]}`}Z` : iso;
}

/** Cards for rollout and preprocess runs, which have no epochs. A rollout's progress is inits written (its
 * `rollout.progress` events, `run.rollout`); a preprocess run's is steps. */
function RunCards({ run, live }: { run: RunSnapshot; live: LiveProgress | null }) {
  const job = currentJob(run);
  const used = toNum(job?.walltime_used_s);
  const limit = toNum(job?.walltime_limit_s);
  const started = parseTime(job?.started_at ?? null);
  const running = run.state === 'running';
  const roll = run.kind === 'rollout' || run.kind === 'realtime';
  const p = run.rollout;
  const done = p?.inits_done ?? null;
  const total = p?.inits_total ?? null;
  // Time left, from the pace so far: only while running, once something is written.
  const left = running && started && done && total && done < total
    ? ((now.value - started) / 1000 / done) * (total - done) : null;
  const ckpt = p?.checkpoint_epoch !== null && p?.checkpoint_epoch !== undefined ? `epoch ${p.checkpoint_epoch + 1}`
    : p?.checkpoint ? p.checkpoint.split('/').pop() ?? p.checkpoint : null;
  return (
    <div class="kpis mon-kpis">
      {roll ? (
        <div class="kpi">
          <span class="eyebrow">Forecasts</span>
          <span class={`v${done === null ? ' na' : ''}`}>{done ?? '—'}{total ? <small> / {total} inits</small> : null}</span>
          {total && done !== null ? <div class="bar"><i style={{ width: `${pct(done, total)}%` }} /></div> : null}
          <span class="d">{p?.last_init ? `latest init ${initTime(p.last_init)}` : running ? 'no progress reported yet' : '—'}
            {p?.steps_per_init ? ` · ${p.steps_per_init} steps each` : ''}
            {left !== null ? ` · about ${duration(left)} left` : ''}</span>
        </div>
      ) : running || live?.batch !== undefined && live?.batch !== null ? (
        <div class="kpi">
          <span class="eyebrow">Steps</span>
          <span class="v">{live?.batch ?? '—'}{live?.batches ? <small> / {live.batches}</small> : null}</span>
          {live?.batch && live.batches ? <div class="bar"><i style={{ width: `${pct(live.batch, live.batches)}%` }} />
          </div> : null}
          <span class="d">{live?.at ? `updated ${ago(live.at, now.value)}` : 'no progress reported yet'}</span>
        </div>
      ) : null}
      {roll ? (
        <div class="kpi" title={p?.checkpoint ?? undefined}>
          <span class="eyebrow">Checkpoint</span>
          <span class={`v${ckpt ? '' : ' na'}`}>{ckpt ?? '—'}</span>
          <span class="d">{ckpt ? 'the model this rollout runs' : 'not reported'}</span>
        </div>
      ) : null}
      <div class="kpi" data-guide={run.jobs.length > 1 ? undefined : 'panel:jobs'}>
        <span class="eyebrow">Job</span>
        <span class="v">{job ? job.index : '—'}<small> / {run.jobs.length || '?'}</small></span>
        {used !== null && limit ? <div class="bar"><i style={{ width: `${pct(used, limit)}%` }} /></div> : null}
        <span class="d">{used !== null ? `walltime ${hm(used)}${limit ? ` of ${hm(limit)}` : ''}` :
          job?.state === 'queued' ? 'waiting in the queue' : '—'}
          {started ? ` · started ${clockTime(started, false)}` : ''}</span>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Job chain (preprocess and rollout runs; a train run's chain is in its Job card)
// ---------------------------------------------------------------------------

function JobChain({ run }: { run: RunSnapshot }) {
  if (run.jobs.length < 2) return null;
  const cur = currentJob(run);
  let failed = false;
  const n = run.jobs.length;
  return (
    <div class="panel" data-guide="panel:jobs">
      <div class="panel-h"><h2>Job chain</h2></div>
      <div class="chain-wrap">
        <ol class="chain mon-tiles" style={{ minWidth: `${Math.min(n, 12) * 86}px` }}>
          {run.jobs.map((j) => {
            const t = jobTile(j, failed);
            if (t.cls === 'fail') failed = true;
            return (
              <li key={j.job_id} class={`job ${t.cls}${cur?.job_id === j.job_id ? ' cur' : ''}`}
                aria-current={cur?.job_id === j.job_id ? 'step' : undefined}
                title={[j.job_id, j.exec_host, j.comment].filter(Boolean).join(' · ')}>
                <b>Job {j.index}</b>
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
// Freshness: only when the numbers may be old
// ---------------------------------------------------------------------------

function Freshness({ run, feed, live }: { run: RunSnapshot; feed: RunFeed; live: boolean }) {
  const [connect, setConnect] = useState<string | null>(null);
  const h = hosts.value.find((x) => x.host === run.host);
  const asOf = parseTime(run.as_of);
  const lastEv = feed.lastEventAt.value;
  const needsLogin = h?.state === 'needs_login';
  const down = h?.state === 'unreachable';
  if (run.stale || needsLogin || down) {
    return (
      <div class="fresh mon-fresh" role="status">
        <StaleBadge>stale</StaleBadge>
        <span>cached {asOf ? ago(asOf, now.value) : 'never'}</span>
        <span>· {needsLogin ? 'needs login' : down ? `${run.host} unreachable${h?.detail ? ` (${h.detail})` : ''}`
          : 'the last sync failed'}</span>
        {needsLogin && h?.transport === 'inproc' ? (
          <button type="button" class="btn small primary" onClick={() => setConnect(run.host)}>Connect</button>
        ) : null}
        {needsLogin && h?.transport !== 'inproc' && h?.login_command ? <Cli always cmd={h.login_command} /> : null}
        {connect ? <ConnectDialog host={connect} onClose={() => setConnect(null)} /> : null}
      </div>
    );
  }
  if (live && feed.status.value === 'reconnecting') {
    return (
      <div class="fresh mon-fresh" role="status">
        <span class="live-dot off" aria-hidden="true" />
        <span>Reconnecting to live updates{lastEv ? ` · last point ${ago(lastEv, now.value)}` : ''}
          {asOf ? ` · as of ${clockTime(asOf)}` : ''}</span>
      </div>
    );
  }
  return null;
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
  // Before the first epoch (failed at epoch 0, queued, planned) the banner and the log are the page.
  // In-epoch points alone (a run that died inside epoch 1) don't make a curve worth showing once it has stopped.
  const hasEpochs = epochs.rows.length > 0 || toNum(run.latest_epoch?.epoch) !== null;
  const body = train && (run.state === 'running' || hasEpochs);
  return (
    <>
      <Freshness run={run} feed={feed} live={live} />
      <ApprovalLine list={x.approvals} />
      <Banner run={run} x={x} />
      <Health run={run} />
      {body ? <TrainCards run={run} rows={epochs.rows} live={progress} /> : null}
      {!train ? <RunCards run={run} live={progress} /> : null}
      {body ? (
        <LossPanel run={run} rows={epochs.rows} rowsError={epochs.error} points={points} mode={mode}
          setMode={setMode} varCol={varCol} varRows={vars.rows} />
      ) : null}
      {body ? (
        <VarPanel run={run} data={vars} selected={mode === 'rmse' ? varCol?.column ?? null : null}
          onSelect={(c) => {
            setVarSel(c);
            setMode('rmse');
          }} />
      ) : null}
      {!train ? <JobChain run={run} /> : null}
      <LiveLog run={run} feed={feed} anchor="log" expanded={run.state === 'failed'} />
    </>
  );
}
