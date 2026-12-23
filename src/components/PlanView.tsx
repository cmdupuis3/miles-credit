// A plan, as HPC built it (the `plan` verb writes nothing): where, resources, chain, GPU-hours against the budget,
// warnings, and behind disclosures the paths, the job scripts and the CLI. Used by the launch dialog, Resume and
// start_run approvals.

import { useState } from 'preact/hooks';
import type { Plan } from '../api/types.gen';
import { budgetLine } from '../lib/budget';
import { amount } from '../lib/format';
import { Cli, CopyButton } from './ui';

function Scripts({ plan }: { plan: Plan }) {
  const [i, setI] = useState(0);
  const n = plan.jobs.length;
  const j = plan.jobs[Math.min(i, n - 1)];
  if (!j) return null;
  return (
    <details>
      <summary>{n === 1 ? 'Job script' : `Job scripts (${n})`}</summary>
      {n > 1 ? (
        <div class="seg small-seg" role="group" aria-label="Job">
          {plan.jobs.map((s, k) => (
            <button type="button" key={s.index} aria-pressed={k === i} onClick={() => setI(k)}>{s.index}</button>
          ))}
        </div>
      ) : null}
      {j.depends_on_index ? <p class="small muted">Starts after job {j.depends_on_index} succeeds (afterok).</p>
        : null}
      <div class="code script"><pre>{j.script}</pre></div>
    </details>
  );
}

export function PlanView({ plan }: { plan: Plan }) {
  const t = plan.target ?? {};
  const b = budgetLine(plan);
  const n = plan.jobs.length;
  const str = (k: string) => (t[k] === null || t[k] === undefined || t[k] === '' ? null : String(t[k]));
  return (
    <div class="col">
      <dl class="plan">
        <dt>Where</dt>
        <dd>{[str('cluster'), str('queue') ? `queue ${str('queue')}` : null, str('account')].filter(Boolean)
          .join(' · ') || plan.host}</dd>
        <dt>Resources</dt>
        <dd>{[str('nodes') ? `${str('nodes')} node(s)` : null, str('gpus') ? `${str('gpus')} GPUs` : null,
          str('cpus') ? `${str('cpus')} CPUs` : null, str('mem')].filter(Boolean).join(' · ') || '—'}
          {str('walltime') ? ` · ${str('walltime')} per job` : ''}</dd>
        <dt>Chain</dt>
        <dd>{n} job{n === 1 ? '' : 's'}
          {plan.epochs_per_job && plan.epochs_total ? ` · ${plan.epochs_per_job} of ${plan.epochs_total} epochs each`
            : ''}</dd>
        <dt>GPU-hours</dt>
        <dd>
          {plan.gpu_hours_estimate !== null ? `at most ~${amount(plan.gpu_hours_estimate)}` : 'unknown'}
          {b ? <div class={b.overPlan || b.overDay ? 'warn-text' : 'muted'}>{b.text}
            {b.overPlan ? ' · over the per-plan budget' : ''}{b.overDay ? ' · over today’s budget' : ''}</div> : null}
        </dd>
        {plan.parent_run_id ? <><dt>Continues</dt><dd><code>{plan.parent_run_id}</code></dd></> : null}
      </dl>
      {plan.warnings.length ? (
        <div class="fmsg w">{plan.warnings.map((w, i) => <span key={i} class="t">{w}</span>)}</div>
      ) : null}
      <details>
        <summary>Paths and command</summary>
        <dl class="plan">
          <dt>Config</dt><dd><code>{plan.config}</code> <CopyButton text={plan.config} /></dd>
          <dt>Writes to</dt><dd><code>{plan.save_loc}</code> <CopyButton text={plan.save_loc} /></dd>
        </dl>
        <Cli always cmd={plan.cli} />
      </details>
      <Scripts plan={plan} />
    </div>
  );
}
