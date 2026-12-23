// One experiment (DESIGN §5.4): its name and state, a few actions, and tabs that follow its lifecycle (setup →
// training → testing → inference, plus files), each with its stage's status. Paths and resources sit behind a
// disclosure; launching is a dialog any stage opens (state/launch.ts).

import type { TargetedKeyboardEvent } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import type { RunSnapshot, StageStatus } from '../api/types.gen';
import { CopyButton, Pill, StaleBadge } from '../components/ui';
import {
  editablePath, runLabel, TABS, toneOf, type Experiment as Exp, type Stage, type Tab,
} from '../lib/experiments';
import { TAB_LABEL } from '../lib/bridge';
import { dateTime } from '../lib/format';
import { navigate } from '../lib/router';
import { pendingFor } from '../state/drafts';
import { closeLaunch, launchRequest, openLaunch } from '../state/launch';
import { report } from '../state/report';
import { pickRun as pickRunFor, selectedRun, streamStatus } from '../state/store';
import { Files } from './Files';
import { Inference, rolloutRuns } from './Inference';
import { LaunchDialog } from './Launch';
import { Monitor } from './Monitor';
import { CancelDialog } from './monitor/Actions';
import { Setup } from './Setup';
import { Testing } from './Testing';

// ---------------------------------------------------------------------------
// Which run each tab shows
// ---------------------------------------------------------------------------

const LIVE = ['running', 'queued', 'planned', 'unknown'];

/** The train run the Training tab shows: the one picked, else the experiment's newest. */
export function trainRun(x: Exp): RunSnapshot | null {
  const s = selectedRun(x);
  return s.kind === 'train' ? s : x.train;
}

/** The run a tab is about, for the header's Cancel. */
function tabRun(x: Exp, tab: Tab): RunSnapshot | null {
  if (tab === 'training') return trainRun(x);
  if (tab === 'inference') {
    const s = selectedRun(x);
    return s.kind === 'rollout' || s.kind === 'realtime' ? s : rolloutRuns(x)[0] ?? null;
  }
  return null;
}

function hasLiveJobs(r: RunSnapshot | null): r is RunSnapshot {
  return !!r && r.jobs.some((j) => ['queued', 'held', 'running', 'unknown'].includes(j.state));
}

// ---------------------------------------------------------------------------
// Tabs with their stage's status
// ---------------------------------------------------------------------------

const TAB_STAGES: Record<Tab, Stage['key'][]> = {
  setup: ['configure', 'check', 'preprocess'],
  training: ['train'],
  testing: ['evaluate'],
  inference: ['rollout'],
  files: [],
};

/** One status for a tab from its stages': a failure wins, then work in progress, then done when all are. */
function tabStatus(x: Exp, tab: Tab): { status: StageStatus; why: string } | null {
  const ss = x.stages.filter((s) => TAB_STAGES[tab].includes(s.key));
  if (!ss.length) return null;
  const why = ss.map((s) => `${s.label}: ${s.status === 'next' ? 'next step' : s.status} (${s.why})`).join('\n');
  for (const st of ['fail', 'active', 'wait', 'next'] as StageStatus[]) {
    if (ss.some((s) => s.status === st)) return { status: st, why };
  }
  return { status: ss.every((s) => s.status === 'done') ? 'done' : 'todo', why };
}

const ICON: Partial<Record<StageStatus, string>> = { done: '✓', fail: '!' };
const STATUS_WORD: Record<StageStatus, string> = {
  done: 'done', active: 'in progress', wait: 'waiting', fail: 'needs attention', next: 'next step', todo: 'not yet',
};

function Tabs({ x, tab }: { x: Exp; tab: Tab }) {
  const ref = useRef<HTMLDivElement>(null);
  const unsaved = pendingFor(selectedRun(x).host, editablePath(x, selectedRun(x)).path);
  const onKey = (e: TargetedKeyboardEvent<HTMLDivElement>) => {
    const i = TABS.indexOf(tab);
    let j = -1;
    if (e.key === 'ArrowRight') j = (i + 1) % TABS.length;
    else if (e.key === 'ArrowLeft') j = (i - 1 + TABS.length) % TABS.length;
    else if (e.key === 'Home') j = 0;
    else if (e.key === 'End') j = TABS.length - 1;
    if (j < 0) return;
    e.preventDefault();
    navigate({ view: 'exp', key: x.key, tab: TABS[j]! });
    setTimeout(() => ref.current?.querySelector<HTMLButtonElement>('[aria-selected="true"]')?.focus(), 0);
  };
  return (
    <div class="tabs life-tabs" role="tablist" aria-label="Experiment lifecycle" ref={ref} onKeyDown={onKey}>
      {TABS.map((t) => {
        const st = tabStatus(x, t);
        return (
          <button type="button" role="tab" key={t} id={`tab-${t}`} class={`tab${st ? ` st-${st.status}` : ''}`}
            data-guide={`tab:${t}`} aria-selected={t === tab} aria-controls="tabpanel" tabIndex={t === tab ? 0 : -1}
            title={st?.why} onClick={() => navigate({ view: 'exp', key: x.key, tab: t })}>
            {st ? <span class="ic" aria-hidden="true">{ICON[st.status] ?? ''}</span> : null}
            {TAB_LABEL[t]}
            {st ? <span class="sr-only">: {STATUS_WORD[st.status]}</span> : null}
            {t === 'setup' && unsaved ? <span class="badge warn" aria-label={`${unsaved} unsaved changes`}>{unsaved}
            </span> : null}
          </button>
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Header
// ---------------------------------------------------------------------------

function resources(run: RunSnapshot): string {
  const t = run.target ?? {};
  return [
    typeof t.cluster === 'string' ? t.cluster : run.host,
    t.queue ? `queue ${String(t.queue)}` : null,
    t.nodes ? `${String(t.nodes)} node${t.nodes === 1 ? '' : 's'}` : null,
    t.gpus ? `${String(t.gpus)} GPUs` : null,
    t.walltime ? `walltime ${String(t.walltime)}` : null,
    t.account ? `account ${String(t.account)}` : null,
  ].filter(Boolean).join(' · ');
}

/** The kind of run the header's Launch… offers on each tab. */
function launchKind(x: Exp, tab: Tab): 'train' | 'rollout' | 'preprocess' {
  if (tab === 'inference' || tab === 'testing') return 'rollout';
  if (tab === 'setup') return 'preprocess';
  if (tab === 'training') return 'train';
  return x.train?.state === 'completed' ? 'rollout' : 'train';
}

function Header({ x, tab }: { x: Exp; tab: Tab }) {
  const [cancel, setCancel] = useState<RunSnapshot | null>(null);
  const run = x.focus;
  const live = LIVE.includes(run.state) && !run.stale;
  const cancellable = [tabRun(x, tab), x.focus].find(hasLiveJobs) ?? null;
  return (
    <div class="xhead">
      <div class="row xtitle">
        <h1 id="xname">{x.name}</h1>
        <Pill tone={toneOf(run.state)} title={run.detail}>{runLabel(run)}</Pill>
        {run.stale ? <StaleBadge>stale</StaleBadge> : live ? (
          <span class="row small muted" title={streamStatus.value === 'open' ? 'Updating live' : 'Reconnecting'}>
            <span class={`live-dot${streamStatus.value === 'open' ? '' : ' off'}`} aria-hidden="true" />
            {streamStatus.value === 'open' ? 'live' : 'reconnecting'}
          </span>
        ) : null}
      </div>
      <div class="row xactions">
        {cancellable ? (
          <button type="button" class="btn small ghost" data-guide="button:cancel"
            onClick={() => setCancel(cancellable)}>Cancel…</button>
        ) : null}
        <button type="button" class="btn small" data-guide="button:launch"
          onClick={() => openLaunch({ key: x.key, kind: launchKind(x, tab) })}>Launch…</button>
        <details class="pop">
          <summary class="btn small ghost">Paths</summary>
          <div class="pop-body">
            {x.saveLoc ? <div><span class="eyebrow">save_loc</span><code>{x.saveLoc}</code>
              <CopyButton text={x.saveLoc} /></div> : null}
            {x.config ? <div><span class="eyebrow">config</span><code>{x.config}</code>
              <CopyButton text={x.config} /></div> : null}
            <div><span class="eyebrow">resources</span><span>{resources(run)}</span></div>
          </div>
        </details>
        {/* With the bridge, Claude reads what's open here; the prompt needn't carry ids (DESIGN §5.10). */}
        <CopyButton label="Ask Claude" text={`Look at the CREDIT experiment I have open in CREDIT Studio (${x.name}).`}
          onCopied={() => report('prompt.copied', `Copied a prompt for Claude about ${x.name}`,
            { save_loc: x.saveLoc, run_id: run.run_id })} />
      </div>
      {cancel ? <CancelDialog run={cancel} onClose={() => setCancel(null)} /> : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Training
// ---------------------------------------------------------------------------

function Training({ x }: { x: Exp }) {
  const run = trainRun(x);
  const trains = x.runs.filter((r) => r.kind === 'train');
  if (!run) {
    return (
      <div class="empty">
        <b>No training run yet.</b>
        <span>Check the config on Setup, then start training.</span>
        <button type="button" class="btn primary" onClick={() => openLaunch({ key: x.key, kind: 'train' })}>
          Start training…</button>
      </div>
    );
  }
  return (
    <>
      {trains.length > 1 ? <RunPicker x={x} runs={trains} current={run} label="Run" /> : null}
      <Monitor key={run.run_id} x={x} run={run} />
    </>
  );
}

export function RunPicker({ x, runs, current, label }: { x: Exp; runs: RunSnapshot[]; current: RunSnapshot;
  label: string }) {
  return (
    <label class="row small muted run-picker">
      {label}
      <select class="btn small" value={current.run_id}
        onChange={(e) => pickRunFor(x, (e.currentTarget as HTMLSelectElement).value)}>
        {runs.map((r, i) => (
          <option key={r.run_id} value={r.run_id}>
            {runLabel(r)} · {dateTime(r.created)}
            {r.parent_run_id ? ' · resume' : ''}{i === 0 ? ' (latest)' : ''}
          </option>
        ))}
      </select>
    </label>
  );
}

// ---------------------------------------------------------------------------

export function Experiment({ x, tab }: { x: Exp; tab: Tab }) {
  const req = launchRequest.value;
  // A launch asked for on another experiment's page doesn't follow the person here.
  useEffect(() => {
    if (req && req.key !== x.key) closeLaunch();
  }, [x.key]);
  return (
    <section class="work" aria-labelledby="xname">
      <Header x={x} tab={tab} />
      <Tabs x={x} tab={tab} />
      <div id="tabpanel" role="tabpanel" aria-labelledby={`tab-${tab}`} class="col" style={{ gap: '16px' }}>
        {tab === 'setup' ? <Setup x={x} /> : null}
        {tab === 'training' ? <Training x={x} /> : null}
        {tab === 'testing' ? <Testing x={x} /> : null}
        {tab === 'inference' ? <Inference x={x} /> : null}
        {tab === 'files' ? <Files x={x} run={selectedRun(x)} /> : null}
      </div>
      {req && req.key === x.key ? <LaunchDialog x={x} req={req} onClose={closeLaunch} /> : null}
    </section>
  );
}
