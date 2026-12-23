// The launch dialog (DESIGN §5.7). Launching is an action of a lifecycle stage, not a tab: Training → Start training or
// Resume, Inference → Roll out, Setup → Preprocess, and the header's Launch… (state/launch.ts). The plan comes from HPC:
// each change (debounced) asks the `plan` verb, which returns the exact scripts, chain and GPU-hours `submit` will use
// and writes nothing. The browser never builds scripts itself, and Submit always goes through a confirmation.

import { useEffect, useRef, useState } from 'preact/hooks';
import { api, ApiError } from '../api/client';
import type { Plan, RunKind, RunSnapshot } from '../api/types.gen';
import { PlanView } from '../components/PlanView';
import { SubmitConfirm } from '../components/SubmitConfirm';
import { Dialog, ErrorNote, Spinner, toast } from '../components/ui';
import type { Experiment } from '../lib/experiments';
import { navigate } from '../lib/router';
import type { LaunchRequest } from '../state/launch';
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

const KIND_LABEL: Record<RunKind, string> = {
  train: 'Train', preprocess: 'Preprocess', rollout: 'Roll out', realtime: 'Realtime',
};

/** Which run a launch of `kind` starts from: its target fills the resources, its config is what runs. */
function baseRun(x: Experiment, kind: RunKind): RunSnapshot {
  if (kind === 'train' || kind === 'rollout') return x.train ?? x.focus;
  return x.focus;
}

function canResumeRun(r: RunSnapshot): boolean {
  return r.kind === 'train' && ['stopped', 'failed', 'cancelled'].includes(r.state);
}

function initial(r: RunSnapshot, req: LaunchRequest): Form {
  const t = r.target ?? {};
  const s = (k: string) => (t[k] === null || t[k] === undefined ? '' : String(t[k]));
  return {
    host: r.host, kind: req.kind, resume: req.kind === 'train' && (req.resume ?? canResumeRun(r)),
    gpus: s('gpus'), nodes: s('nodes'), walltime: s('walltime'), account: s('account'), queue: s('queue'),
    chain: req.kind === 'train' && r.kind === 'train' ? String(r.jobs.length || '') : '', jobs: '',
  };
}

/** Which form field an HPC validation error is about: HPC names it in `error.data.field`. */
function fieldOf(e: unknown): keyof Form | null {
  if (!(e instanceof ApiError)) return null;
  const k = e.data.field;
  return typeof k === 'string' && FIELDS.some((f) => f.key === k) ? (k as keyof Form) : null;
}

export function LaunchDialog({ x, req, onClose }: { x: Experiment; req: LaunchRequest; onClose: () => void }) {
  const base = baseRun(x, req.kind);
  const [form, setForm] = useState<Form>(() => initial(base, req));
  const [plan, setPlan] = useState<Plan | null>(null);
  const [planning, setPlanning] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [confirm, setConfirm] = useState(false);
  const seq = useRef(0);
  const run = baseRun(x, form.kind);
  const host = hosts.value.find((h) => h.host === form.host);
  const cluster = host?.hello?.system ?? String(run.target?.cluster ?? form.host);
  const canResume = form.kind === 'train' && canResumeRun(run);
  const config = run.config ?? x.config;

  const set = (k: keyof Form, v: string | boolean) => {
    setForm((f) => ({ ...f, [k]: v }));
    setConfirm(false);
  };

  useEffect(() => {
    if (!config) return;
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
          : await api.plan({ kind: form.kind, config, scheduler: 'pbs', cluster, options, host: form.host });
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
  const usable = hosts.value.filter((h) => h.state !== 'unreachable');
  const title = form.resume && canResume ? `Resume ${x.name}` : `${KIND_LABEL[form.kind]} · ${x.name}`;

  return (
    <Dialog wide title={title} onClose={onClose}
      footer={
        <>
          <button type="button" class="btn" onClick={onClose}>Close</button>
          {!confirm ? (
            <button type="button" class="btn primary" data-guide="button:submit" disabled={!plan || planning}
              onClick={() => setConfirm(true)}>Submit…</button>
          ) : null}
        </>
      }>
      {!config ? <div class="empty">No config recorded for this experiment.</div> : (
        <div class="launch">
          <div class="col" style={{ gap: '12px' }}>
            <div class="seg" role="group" aria-label="What to run">
              {(['train', 'preprocess', 'rollout', 'realtime'] as RunKind[]).map((k) => (
                <button type="button" key={k} aria-pressed={form.kind === k} disabled={k === 'realtime'}
                  title={k === 'realtime' ? 'Realtime needs an init time and steps: use the CLI for now' : undefined}
                  onClick={() => set('kind', k)}>{KIND_LABEL[k]}</button>
              ))}
            </div>
            {form.kind === 'train' && canResume ? (
              <label class="toggle">
                <input type="checkbox" checked={form.resume}
                  onChange={(e) => set('resume', (e.currentTarget as HTMLInputElement).checked)} />
                Continue from the last checkpoint
                {run.last_checkpoint?.epoch !== null && run.last_checkpoint?.epoch !== undefined
                  ? ` (after epoch ${run.last_checkpoint.epoch + 1})` : ''}
              </label>
            ) : null}
            {form.kind === 'train' && !canResume && x.train && ['running', 'queued'].includes(x.train.state) ? (
              <p class="fmsg w"><span class="t">A training run is already {x.train.state} in this experiment; this
                starts another one into the same <code>save_loc</code>.</span></p>
            ) : null}
            {form.kind === 'rollout' ? (
              <p class="small muted">Each of <code>--jobs N</code> jobs repeats the same work (a known CREDIT limit),
                so pick N yourself.</p>
            ) : null}
            {usable.length > 1 ? (
              <div class="seg" role="group" aria-label="Where">
                {usable.map((h) => (
                  <button type="button" key={h.host} aria-pressed={form.host === h.host}
                    disabled={h.state !== 'connected' && h.state !== 'local'} title={h.state.replace('_', ' ')}
                    onClick={() => set('host', h.host)}>{h.host}</button>
                ))}
              </div>
            ) : null}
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
            <p class="small muted">Empty fields use the config's <code>pbs</code> block.</p>
          </div>
          <div class="col" data-guide="panel:plan" style={{ gap: '10px' }}>
            <div class="row" style={{ justifyContent: 'space-between' }}>
              <h3 class="plan-h">Plan</h3>
              {planning ? <span class="row small muted"><Spinner /> planning on {form.host}…</span> : null}
            </div>
            {!errField ? <ErrorNote error={error} /> : null}
            {plan ? <PlanView plan={plan} /> : !planning && !error ? <p class="muted small">No plan yet.</p> : null}
            {confirm && plan ? (
              <SubmitConfirm plan={plan} onBack={() => setConfirm(false)} onSubmitted={(snap) => {
                putRun(snap);
                void loadRuns();
                toast(`Submitted: ${snap.detail}`);
                onClose();
                navigate({ view: 'exp', key: x.key,
                  tab: snap.kind === 'rollout' || snap.kind === 'realtime' ? 'inference'
                    : snap.kind === 'preprocess' ? 'setup' : 'training' });
              }} />
            ) : null}
          </div>
        </div>
      )}
    </Dialog>
  );
}
