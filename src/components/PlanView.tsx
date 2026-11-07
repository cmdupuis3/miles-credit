// A plan, as HPC built it (the `plan` verb writes nothing): where, resources, chain, GPU-hours against the budget,
// warnings, each job's script, and the CLI. Used by Resume, Launch and start_run approvals.

import type { HostPolicy } from '../api/extra';
import type { Plan } from '../api/types.gen';
import { budgetLine } from '../lib/budget';
import { amount, toNum } from '../lib/format';
import { hosts } from '../state/store';
import { Cli } from './ui';

export { budgetLine };

export function policyOf(host: string): HostPolicy | null {
  return hosts.value.find((h) => h.host === host)?.hello?.policy ?? null;
}

export function PlanView({ plan, budgets, used }: {
  plan: Plan;
  budgets?: HostPolicy['budgets'] | null;
  used?: number | null;
}) {
  const t = plan.target ?? {};
  const pol = policyOf(plan.host);
  const b = budgetLine(toNum(plan.gpu_hours_estimate), budgets ?? pol?.budgets, used ?? pol?.used_gpu_hours_24h);
  const n = plan.jobs.length;
  const str = (k: string) => (t[k] === null || t[k] === undefined || t[k] === '' ? null : String(t[k]));
  return (
    <div class="col">
      <dl class="plan">
        <dt>Where</dt>
        <dd>{[str('cluster'), str('queue') ? `queue ${str('queue')}` : null, str('server')].filter(Boolean).join(' · ')
          || plan.host}</dd>
        {str('account') ? <><dt>Account</dt><dd>{str('account')}</dd></> : null}
        <dt>Resources</dt>
        <dd>{[str('nodes') ? `${str('nodes')} node(s)` : null, str('gpus') ? `${str('gpus')} GPUs` : null,
          str('cpus') ? `${str('cpus')} CPUs` : null, str('mem')].filter(Boolean).join(' · ') || '—'}</dd>
        <dt>Walltime</dt><dd>{str('walltime') ?? '—'} per job</dd>
        <dt>Chain</dt>
        <dd>{n} job{n === 1 ? '' : 's'}{n > 1 ? ', each after the previous one succeeds (afterok)' : ''}
          {plan.epochs_per_job && plan.epochs_total ? ` · ${plan.epochs_per_job} of ${plan.epochs_total} epochs per job`
            : ''}</dd>
        <dt>GPU-hours</dt>
        <dd>
          {plan.gpu_hours_estimate !== null ? `at most ~${amount(plan.gpu_hours_estimate)}` : 'unknown'}
          {b ? <div class={b.overPlan || b.overDay ? 'warn-text' : 'muted'}>{b.text}
            {b.overPlan ? ' · over the per-plan budget' : ''}{b.overDay ? ' · over today’s budget' : ''}</div> : null}
        </dd>
        <dt>Config</dt><dd><code>{plan.config}</code></dd>
        <dt>Writes to</dt><dd><code>{plan.save_loc}</code></dd>
        {plan.parent_run_id ? <><dt>Continues</dt><dd><code>{plan.parent_run_id}</code></dd></> : null}
      </dl>
      {plan.warnings.length ? (
        <div class="fmsg w">{plan.warnings.map((w, i) => <span key={i} class="t">{w}</span>)}</div>
      ) : null}
      {plan.jobs.map((j) => (
        <details key={j.index}>
          <summary>Job {j.index} script{j.depends_on_index ? ` (after job ${j.depends_on_index})` : ''}</summary>
          <div class="code script"><pre>{j.script}</pre></div>
        </details>
      ))}
      <Cli cmd={plan.cli} />
    </div>
  );
}
