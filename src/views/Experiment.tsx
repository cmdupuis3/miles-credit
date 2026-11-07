// One experiment (DESIGN §5.4): name and state, paths, the lifecycle strip, and the tabs.

import type { TargetedKeyboardEvent } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { CopyButton, Pill, StaleBadge } from '../components/ui';
import { editablePath, stages, toneOf, runLabel, type Experiment as Exp, type Stage, type Tab } from '../lib/experiments';
import { dateTime } from '../lib/format';
import { navigate } from '../lib/router';
import type { RunSnapshot } from '../api/types.gen';
import { ErrorNote, Spinner } from '../components/ui';
import { pendingFor } from '../state/drafts';
import { report } from '../state/report';
import { pickRun as pick, selectedRun } from '../state/selection';
import type { Config as ConfigView } from './Config';
import { Files } from './Files';
import { Launch } from './Launch';
import { Monitor } from './Monitor';
import { Results } from './Results';

/** The config editor brings a YAML parser, so it loads when first opened, not with the Monitor. */
function LazyConfig(props: { x: Exp; run: RunSnapshot }) {
  const [View, setView] = useState<typeof ConfigView | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    import('./Config').then((m) => setView(() => m.Config), setError);
  }, []);
  if (error) return <ErrorNote error={error} />;
  return View ? <View {...props} /> : <p class="row muted"><Spinner /> Loading the editor…</p>;
}

const ICON: Record<string, string> = { done: '✓', fail: '!' };

function StageStrip({ x, tab }: { x: Exp; tab: Tab }) {
  const list = stages(x);
  return (
    <nav class="life" aria-label="Lifecycle">
      {list.map((s: Stage) => (
        <button type="button" key={s.key} class={`stage ${s.status}`}
          title={`${s.label}: ${s.status === 'next' ? 'next step' : s.status} (${s.why})`}
          aria-current={s.tab === tab && s.key === 'train' ? 'step' : undefined}
          onClick={() => navigate({ view: 'exp', key: x.key, tab: s.tab })}>
          <span class="st">
            <span class="ic" aria-hidden="true">{ICON[s.status] ?? ''}</span>
            {s.label}
            <span class="sr-only">: {s.status === 'next' ? 'next step' : s.status}</span>
          </span>
          <span class="cmd">{s.cmd}</span>
        </button>
      ))}
    </nav>
  );
}

const TABS: { id: Tab; label: string }[] = [
  { id: 'monitor', label: 'Monitor' },
  { id: 'config', label: 'Config' },
  { id: 'launch', label: 'Launch' },
  { id: 'results', label: 'Results' },
  { id: 'files', label: 'Files' },
];

function Tabs({ x, tab }: { x: Exp; tab: Tab }) {
  const ref = useRef<HTMLDivElement>(null);
  const unsaved = pendingFor(selectedRun(x).host, editablePath(x, selectedRun(x)).path);
  const onKey = (e: TargetedKeyboardEvent<HTMLDivElement>) => {
    const i = TABS.findIndex((t) => t.id === tab);
    let j = -1;
    if (e.key === 'ArrowRight') j = (i + 1) % TABS.length;
    else if (e.key === 'ArrowLeft') j = (i - 1 + TABS.length) % TABS.length;
    else if (e.key === 'Home') j = 0;
    else if (e.key === 'End') j = TABS.length - 1;
    if (j < 0) return;
    e.preventDefault();
    navigate({ view: 'exp', key: x.key, tab: TABS[j]!.id });
    setTimeout(() => ref.current?.querySelector<HTMLButtonElement>('[aria-selected="true"]')?.focus(), 0);
  };
  return (
    <div class="tabs" role="tablist" aria-label="Experiment views" ref={ref} onKeyDown={onKey}>
      {TABS.map((t) => (
        <button type="button" role="tab" key={t.id} id={`tab-${t.id}`} class="tab" data-guide={`tab:${t.id}`}
          aria-selected={t.id === tab}
          aria-controls="tabpanel" tabIndex={t.id === tab ? 0 : -1}
          onClick={() => navigate({ view: 'exp', key: x.key, tab: t.id })}>
          {t.label}
          {t.id === 'monitor' && x.attention ? <span class="badge err" aria-label="needs attention">!</span> : null}
          {t.id === 'config' && unsaved ? <span class="badge warn" aria-label={`${unsaved} unsaved changes`}>{unsaved}
          </span> : null}
        </button>
      ))}
    </div>
  );
}

export function Experiment({ x, tab }: { x: Exp; tab: Tab }) {
  const run = selectedRun(x);
  const t = run.target ?? {};
  const res = [
    typeof t.cluster === 'string' ? t.cluster : run.host,
    t.queue ? `queue ${String(t.queue)}` : null,
    t.nodes ? `${String(t.nodes)} node${t.nodes === 1 ? '' : 's'}` : null,
    t.gpus ? `${String(t.gpus)} GPUs` : null,
    t.walltime ? `walltime ${String(t.walltime)}` : null,
    t.account ? `account ${String(t.account)}` : null,
  ].filter(Boolean).join(' · ');
  return (
    <section class="work" aria-labelledby="xname">
      <div class="xhead">
        <div class="col">
          <div class="row">
            <h1 id="xname">{x.name}</h1>
            <Pill tone={toneOf(run.state)} title={run.detail}>{runLabel(run)}</Pill>
            {run.stale ? <StaleBadge>stale</StaleBadge> : null}
          </div>
          <div class="meta">
            {x.saveLoc ? <span>save_loc <code>{x.saveLoc}</code> <CopyButton text={x.saveLoc} /></span> : null}
            {x.config ? <span>config <code>{x.config}</code> <CopyButton text={x.config} /></span> : null}
            <span>{res}</span>
          </div>
        </div>
        <span class="row small">
          {/* With the bridge, Claude reads what's open here; the prompt needn't carry ids (DESIGN §5.10). */}
          <CopyButton label="Ask Claude" text={`Look at the CREDIT experiment I have open in CREDIT Studio (${x.name}).`}
            onCopied={() => report('prompt.copied', `Copied a prompt for Claude about ${x.name}`,
              { save_loc: x.saveLoc, run_id: run.run_id })} />
        </span>
        {x.runs.length > 1 ? (
          <label class="row small muted">
            Run
            <select class="btn small" value={run.run_id}
              onChange={(e) => pick(x, (e.currentTarget as HTMLSelectElement).value)}>
              {x.runs.map((r) => (
                <option key={r.run_id} value={r.run_id}>
                  {r.kind} · {runLabel(r).toLowerCase()} · {dateTime(r.created)}
                </option>
              ))}
            </select>
          </label>
        ) : null}
      </div>
      <StageStrip x={x} tab={tab} />
      <Tabs x={x} tab={tab} />
      <div id="tabpanel" role="tabpanel" aria-labelledby={`tab-${tab}`} class="col" style={{ gap: '16px' }}>
        {tab === 'monitor' ? <Monitor key={run.run_id} x={x} run={run} /> : null}
        {tab === 'config' ? <LazyConfig x={x} run={run} /> : null}
        {tab === 'launch' ? <Launch x={x} run={run} /> : null}
        {tab === 'results' ? <Results x={x} run={run} /> : null}
        {tab === 'files' ? <Files x={x} run={run} /> : null}
      </div>
    </section>
  );
}
