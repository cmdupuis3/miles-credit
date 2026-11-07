// Resume and Cancel from the Monitor. Both show what will happen before anything spends allocation or kills a job,
// and neither is ever one click (DESIGN §6).

import { useEffect, useState } from 'preact/hooks';
import { api } from '../../api/client';
import type { Plan, RunSnapshot } from '../../api/types.gen';
import { PlanView } from '../../components/PlanView';
import { SubmitConfirm } from '../../components/SubmitConfirm';
import { Cli, Dialog, ErrorNote, Spinner, toast } from '../../components/ui';
import { shq, toNum } from '../../lib/format';
import { loadRuns, putRun } from '../../state/store';

/** Epochs a resume still has to run, and a chain that covers them. */
function remaining(run: RunSnapshot): { epochs: number | null; chain: number | null } {
  const total = run.epochs_total;
  const per = run.epochs_per_job;
  const done = toNum(run.latest_epoch?.epoch);
  if (!total || done === null) return { epochs: null, chain: null };
  const left = Math.max(0, total - (done + 1));
  return { epochs: left, chain: per ? Math.max(1, Math.ceil(left / per)) : null };
}

export function ResumeDialog({ run, onClose }: { run: RunSnapshot; onClose: () => void }) {
  const left = remaining(run);
  const [chain, setChain] = useState(String(left.chain ?? ''));
  const [walltime, setWalltime] = useState(String(run.target?.walltime ?? ''));
  const [plan, setPlan] = useState<Plan | null>(null);
  const [planning, setPlanning] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [confirming, setConfirming] = useState(false);

  const doPlan = async () => {
    setPlanning(true);
    setError(null);
    setPlan(null);
    const options: Record<string, unknown> = {};
    if (chain.trim()) options.chain = Number(chain);
    if (walltime.trim() && walltime !== String(run.target?.walltime ?? '')) options.walltime = walltime.trim();
    try {
      setPlan(await api.resume(run.run_id, { options }));
    } catch (e) {
      setError(e);
    }
    setPlanning(false);
  };
  useEffect(() => {
    void doPlan();
  }, []);

  const ckpt = run.last_checkpoint?.epoch;
  return (
    <Dialog wide title={`Resume ${run.name}`} onClose={onClose}
      footer={
        <>
          <button type="button" class="btn" onClick={onClose}>Cancel</button>
          {!confirming ? (
            <button type="button" class="btn primary" disabled={!plan || planning}
              onClick={() => setConfirming(true)}>Submit…</button>
          ) : null}
        </>
      }>
      <p>A resume is a new run that continues <code>{run.run_id}</code> from its last checkpoint
        {ckpt !== null && ckpt !== undefined ? ` (after epoch ${ckpt + 1})` : ''}
        {left.epochs !== null ? `, with ${left.epochs} epochs to go` : ''}. The plan below comes from HPC: the exact
        scripts <code>submit</code> will use. Nothing is submitted until you confirm.</p>
      <div class="fgroup">
        <div class="field">
          <label for="r-chain">Jobs in the chain <span class="k">--chain</span></label>
          <input id="r-chain" type="number" min="1" max="50" value={chain}
            onInput={(e) => setChain((e.currentTarget as HTMLInputElement).value)} />
          {run.epochs_per_job ? <span class="help">{run.epochs_per_job} epochs per job</span> : null}
        </div>
        <div class="field">
          <label for="r-wall">Walltime per job <span class="k">--walltime</span></label>
          <input id="r-wall" type="text" value={walltime} placeholder="12:00:00"
            onInput={(e) => setWalltime((e.currentTarget as HTMLInputElement).value)} />
        </div>
      </div>
      <div class="row">
        <button type="button" class="btn small" disabled={planning} onClick={doPlan}>Plan again</button>
        {planning ? <span class="row small muted"><Spinner /> Planning on {run.host}…</span> : null}
      </div>
      <ErrorNote error={error} />
      {plan ? <PlanView plan={plan} /> : null}
      {confirming && plan ? (
        <SubmitConfirm plan={plan} onBack={() => setConfirming(false)} onSubmitted={(snap) => {
          putRun(snap);
          void loadRuns();
          toast(`Submitted ${snap.name}: ${snap.detail}`);
          onClose();
        }} />
      ) : null}
    </Dialog>
  );
}

export function CancelDialog({ run, onClose }: { run: RunSnapshot; onClose: () => void }) {
  const live = run.jobs.filter((j) => ['queued', 'held', 'running', 'unknown'].includes(j.state));
  const running = live.filter((j) => j.state === 'running');
  const [scope, setScope] = useState<'all' | 'pending'>('all');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const affected = scope === 'all' ? live : live.filter((j) => j.state !== 'running');
  const scheduler = String(run.target?.scheduler ?? 'pbs');
  const ids = affected.map((j) => shq(j.job_id)).join(' ');
  const cli = !ids ? null : scheduler === 'slurm' ? `scancel ${ids}` : scheduler === 'local' ? null : `qdel ${ids}`;
  return (
    <Dialog title={`Cancel ${run.name}?`} onClose={onClose}
      footer={
        <>
          <button type="button" class="btn" onClick={onClose}>Keep it</button>
          <button type="button" class="btn danger" disabled={busy || !affected.length} onClick={async () => {
            setBusy(true);
            setError(null);
            try {
              const res = await api.cancel(run.run_id, { scope });
              const errs = Object.entries(res.errors);
              toast(errs.length ? `Cancelled ${res.cancelled.length}; ${errs.length} failed` :
                `Cancelled ${res.cancelled.length} job${res.cancelled.length === 1 ? '' : 's'}`, errs.length > 0);
              void loadRuns();
              onClose();
            } catch (e) {
              setError(e);
            }
            setBusy(false);
          }}>{busy ? 'Cancelling…' : `Cancel ${affected.length} job${affected.length === 1 ? '' : 's'}`}</button>
        </>
      }>
      <p>These are the run's live jobs now. They may change before you confirm; the studio cancels whatever is live
        then.</p>
      <ul class="small">
        {live.map((j) => (
          <li key={j.job_id}><code>{j.job_id}</code> · job {j.index} · {j.state}
            {scope === 'pending' && j.state === 'running' ? ' (keeps running)' : ''}</li>
        ))}
      </ul>
      {running.length ? (
        <div class="row">
          <label class="toggle"><input type="radio" name="scope" checked={scope === 'all'}
            onChange={() => setScope('all')} /> Everything, including the running job</label>
          <label class="toggle"><input type="radio" name="scope" checked={scope === 'pending'}
            onChange={() => setScope('pending')} /> Only the waiting jobs; let the running one finish</label>
        </div>
      ) : null}
      <ErrorNote error={error} />
      <Cli cmd={cli} />
    </Dialog>
  );
}
