// Launch (DESIGN §5.7). The plan comes from HPC: each change (debounced) asks the `plan` verb, which returns the exact
// scripts, chain and GPU-hours `submit` will use and writes nothing. The browser never builds scripts itself, and
// Submit always goes through a confirmation.

import { useEffect, useRef, useState } from 'preact/hooks';
import { api, ApiError } from '../api/client';
import type { Plan, RunKind, RunSnapshot } from '../api/types.gen';
import { PlanView } from '../components/PlanView';
import { SubmitConfirm } from '../components/SubmitConfirm';
import { ErrorNote, Spinner, toast } from '../components/ui';
import type { Experiment } from '../lib/experiments';
import { navigate } from '../lib/router';
import { hosts, loadRuns, putRun } from '../state/store';

interface Form {
  host: string;
  kind: RunKind;
  resume: boolean;
  gpus: string;
  nodes: string;
  walltime: string;
  account: string;
  queue: string;
  chain: string;
  jobs: string;
}

const FIELDS: { key: keyof Form; label: string; flag: string; placeholder?: string; kinds?: RunKind[] }[] = [
  { key: 'gpus', label: 'GPUs per node', flag: '--gpus', placeholder: '4' },
  { key: 'nodes', label: 'Nodes', flag: '--nodes', placeholder: '1' },
  { key: 'walltime', label: 'Walltime per job', flag: '--walltime', placeholder: '12:00:00' },
  { key: 'account', label: 'Account', flag: '--account', placeholder: 'NAML0001' },
  { key: 'queue', label: 'Queue', flag: '--queue', placeholder: 'main' },
  { key: 'chain', label: 'Jobs in the chain', flag: '--chain', placeholder: '1', kinds: ['train'] },
  { key: 'jobs', label: 'Parallel jobs', flag: '--jobs', placeholder: '1', kinds: ['rollout'] },
];

function initial(run: RunSnapshot): Form {
  const t = run.target ?? {};
  const s = (k: string) => (t[k] === null || t[k] === undefined ? '' : String(t[k]));
  const stopped = run.kind === 'train' && ['stopped', 'failed', 'cancelled'].includes(run.state);
  return {
    host: run.host, kind: stopped || run.kind !== 'train' ? run.kind : run.state === 'completed' ? 'rollout' : 'train',
    resume: stopped, gpus: s('gpus'), nodes: s('nodes'), walltime: s('walltime'), account: s('account'),
    queue: s('queue'), chain: run.kind === 'train' ? String(run.jobs.length || '') : '', jobs: '',
  };
}

/** Which form field an HPC validation message is about ("options.walltime ... is not allowed"). */
function fieldOf(e: unknown): keyof Form | null {
  if (!(e instanceof ApiError)) return null;
  const m = /options\.(\w+)/.exec(e.message) ?? /\b(walltime|account|queue|gpus|nodes|chain|jobs)\b/.exec(e.message);
  const k = m?.[1];
  return k && FIELDS.some((f) => f.key === k) ? (k as keyof Form) : null;
}

export function Launch({ x, run }: { x: Experiment; run: RunSnapshot }) {
  const [form, setForm] = useState<Form>(() => initial(run));
  const [plan, setPlan] = useState<Plan | null>(null);
  const [planning, setPlanning] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [confirm, setConfirm] = useState(false);
  const seq = useRef(0);
  const host = hosts.value.find((h) => h.host === form.host);
  const cluster = host?.hello?.system ?? String(run.target?.cluster ?? form.host);
  const canResume = form.kind === 'train' && run.kind === 'train' && run.state !== 'running' && run.state !== 'queued';

  const set = (k: keyof Form, v: string | boolean) => {
    setForm((f) => ({ ...f, [k]: v }));
    setConfirm(false);
  };

  useEffect(() => {
    const my = ++seq.current;
    const t = setTimeout(async () => {
      setPlanning(true);
      const options: Record<string, unknown> = {};
      for (const f of FIELDS) {
        if (f.kinds && !f.kinds.includes(form.kind)) continue;
        const v = String(form[f.key]).trim();
        if (!v) continue;
        options[f.key] = ['gpus', 'nodes', 'chain', 'jobs'].includes(f.key) && /^\d+$/.test(v) ? Number(v) : v;
      }
      try {
        const p = form.resume && canResume
          ? await api.resume(run.run_id, { options })
          : await api.plan({ kind: form.kind, config: (run.config ?? x.config)!, scheduler: 'pbs', cluster,
            options: { ...options, ...(form.kind === 'train' && form.resume ? { reload: true } : {}) },
            host: form.host });
        if (my !== seq.current) return;
        setPlan(p);
        setError(null);
      } catch (e) {
        if (my !== seq.current) return;
        setPlan(null);
        setError(e);
      }
      if (my === seq.current) setPlanning(false);
    }, 700);
    return () => clearTimeout(t);
  }, [JSON.stringify(form)]);

  const errField = fieldOf(error);
  const config = run.config ?? x.config;
  if (!config) return <div class="empty">No config recorded for this experiment.</div>;

  return (
    <div class="grid-even">
      <div class="col" style={{ gap: '14px' }}>
        <div class="panel col">
          <h2>Where</h2>
          <div class="targets">
            <button type="button" class="target" disabled title="Login nodes are shared: training goes to the queue">
              <b>This machine</b><span>login nodes are shared</span>
            </button>
            {hosts.value.map((h) => (
              <button type="button" class="target" key={h.host} aria-pressed={form.host === h.host}
                disabled={h.state === 'unreachable'} onClick={() => set('host', h.host)}>
                <b>{h.host}</b>
                <span>{h.state === 'connected' ? h.hello?.system ?? 'connected' : h.state.replace('_', ' ')}</span>
              </button>
            ))}
          </div>
        </div>
        <div class="panel col">
          <h2>What</h2>
          <div class="seg" role="group" aria-label="Kind">
            {(['train', 'preprocess', 'rollout', 'realtime'] as RunKind[]).map((k) => (
              <button type="button" key={k} aria-pressed={form.kind === k} disabled={k === 'realtime'}
                title={k === 'realtime' ? 'Realtime needs an init time and steps: use the CLI for now' : undefined}
                onClick={() => set('kind', k)}>{k}</button>
            ))}
          </div>
          {form.kind === 'train' ? (
            <label class="toggle">
              <input type="checkbox" checked={form.resume} disabled={!canResume}
                onChange={(e) => set('resume', (e.currentTarget as HTMLInputElement).checked)} />
              Resume from the last checkpoint <code class="faint">--reload</code>
              {form.resume && canResume ? <span class="small muted"> · continues <code>{run.run_id}</code></span> : null}
            </label>
          ) : null}
          {form.kind === 'rollout' ? (
            <p class="small muted">Rollout repeats the same work in each of <code>--jobs N</code> jobs (a known CREDIT
              limit), so pick N yourself.</p>
          ) : null}
          <p class="small">Config <code>{config}</code></p>
        </div>
        <div class="panel col">
          <h2>Resources</h2>
          <div class="fgroup">
            {FIELDS.filter((f) => !f.kinds || f.kinds.includes(form.kind)).map((f) => (
              <div class={`field${errField === f.key ? ' has-e' : ''}`} key={f.key}>
                <label for={`l-${f.key}`}>{f.label} <span class="k">{f.flag}</span></label>
                <input id={`l-${f.key}`} type="text" value={String(form[f.key])} placeholder={f.placeholder}
                  spellcheck={false} onInput={(e) => set(f.key, (e.currentTarget as HTMLInputElement).value)} />
                {errField === f.key && error instanceof ApiError ? <span class="fmsg e">{error.message}</span> : null}
              </div>
            ))}
          </div>
          <p class="small muted">Empty fields use the config's <code>pbs</code> block. HPC checks every value with
            the same rules <code>submit</code> applies.</p>
        </div>
      </div>
      <div class="col" style={{ gap: '14px' }}>
        <div class="panel col" data-guide="panel:plan">
          <div class="panel-h" style={{ marginBottom: 0 }}>
            <h2>Job plan</h2>
            {planning ? <span class="row small muted"><Spinner /> planning on {form.host}…</span> :
              plan ? <span class="src">from HPC · expires {new Date(plan.expires_at).toLocaleTimeString()}</span> : null}
          </div>
          {!errField ? <ErrorNote error={error} /> : null}
          {plan ? <PlanView plan={plan} /> : !planning && !error ? <p class="muted small">No plan yet.</p> : null}
          <div class="row">
            {!confirm ? (
              <button type="button" class="btn primary" data-guide="button:submit" disabled={!plan || planning}
                onClick={() => setConfirm(true)}>
                Submit…</button>
            ) : null}
          </div>
          {confirm && plan ? (
            <SubmitConfirm plan={plan} onBack={() => setConfirm(false)} onSubmitted={(snap) => {
              putRun(snap);
              void loadRuns();
              toast(`Submitted: ${snap.detail}`);
              navigate({ view: 'exp', key: x.key, tab: 'monitor' });
            }} />
          ) : null}
        </div>
      </div>
    </div>
  );
}
