// The last step before a plan spends allocation (DESIGN §5.7, §6): what will be submitted where, and for a plan over
// the per-plan budget, the GPU-hours typed by the person. Only this browser session can send that confirmation;
// HPC checks it against its own estimate and still enforces the daily limit, which has no override.

import { useState } from 'preact/hooks';
import { api, ApiError } from '../api/client';
import type { Plan, RunSnapshot } from '../api/types.gen';
import { budgetLine, confirmAmount, isPerPlanRefusal } from '../lib/budget';
import { amount, toNum } from '../lib/format';
import { policyOf } from './PlanView';
import { ErrorNote } from './ui';

export function TypedConfirm({ want, note, value, onInput, id }: {
  want: number;
  note: string;
  value: string;
  onInput: (v: string) => void;
  id: string;
}) {
  return (
    <div class="typed">
      <label for={id}>{note}: type <b class="mono">{want}</b> to confirm</label>
      <input id={id} inputMode="decimal" autocomplete="off" spellcheck={false} value={value}
        onInput={(e) => onInput((e.currentTarget as HTMLInputElement).value)} />
    </div>
  );
}

export function SubmitConfirm({ plan, onSubmitted, onBack }: {
  plan: Plan;
  onSubmitted: (snap: RunSnapshot) => void;
  onBack: () => void;
}) {
  const pol = policyOf(plan.host);
  const gpu = toNum(plan.gpu_hours_estimate);
  const b = budgetLine(gpu, pol?.budgets, pol?.used_gpu_hours_24h);
  const [typed, setTyped] = useState('');
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const refused = error instanceof ApiError && isPerPlanRefusal(error);
  const want = gpu !== null && Number.isFinite(gpu) ? confirmAmount(gpu) : null;
  const needsTyped = want !== null && (Boolean(b?.overPlan) || refused);
  const typedOk = !needsTyped || Number(typed.trim()) === want;
  const n = plan.jobs.length;

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      onSubmitted(await api.start(plan.plan_id, needsTyped && want !== null ? { confirm_gpu_hours: want } : {}));
    } catch (e) {
      setError(e);
    }
    setBusy(false);
  };

  return (
    <div class="confirm" role="alert">
      <b>Submit {n} job{n === 1 ? '' : 's'}{gpu !== null ? `, up to ~${amount(gpu)} GPU-hours,` : ''} to
        {' '}{String(plan.target?.cluster ?? plan.host)}
        {plan.target?.account ? ` on account ${String(plan.target.account)}` : ''}?</b>
      {needsTyped && want !== null ? (
        <TypedConfirm id={`confirm-${plan.plan_id}`} want={want} value={typed} onInput={setTyped}
          note={`Over the per-plan budget${b ? ` (${b.text})` : ''}`} />
      ) : null}
      {b?.overDay ? <span class="warn-text">Over today's budget ({b.text}): HPC will refuse it, and the daily limit
        has no override. Plan a smaller run, or wait for earlier submissions to leave the 24-hour window.</span> : null}
      {refused && !typedOk ? null : <ErrorNote error={error} />}
      <span class="small muted">The plan expires {new Date(plan.expires_at).toLocaleTimeString()}. If the config
        changed on HPC since it was made, the submit is refused and nothing runs.</span>
      <div class="row">
        <button type="button" class="btn primary" disabled={busy || !typedOk} onClick={() => void submit()}>
          {busy ? 'Submitting…' : `Submit ${n} job${n === 1 ? '' : 's'}`}</button>
        <button type="button" class="btn" disabled={busy} onClick={onBack}>Back</button>
      </div>
    </div>
  );
}
