// The budget line shown with every plan (DESIGN §5.7). Budgets are enforced by `submit` on HPC; where a plan stands
// (`plan.budget`) is worked out by the studio, so Claude's plan_run and this line agree. This only formats it.

import { amount, toNum } from './format';
import type { Plan } from '../api/types.gen';

export interface BudgetLine {
  text: string;
  overPlan: boolean;
  overDay: boolean;
}

/** "0.17 of 50 GPU-h per plan · 12 of 200 today" (DESIGN §5.7). */
export function budgetLine(plan: Pick<Plan, 'gpu_hours_estimate' | 'budget'>): BudgetLine | null {
  const gpuHours = toNum(plan.gpu_hours_estimate);
  const b = plan.budget ?? null;
  const perPlan = toNum(b?.per_plan);
  const perDay = toNum(b?.per_day);
  const used = toNum(b?.used_24h);
  if (gpuHours === null && perPlan === null && perDay === null) return null;
  const parts: string[] = [];
  if (gpuHours !== null) parts.push(perPlan !== null ? `${amount(gpuHours)} of ${perPlan} GPU-h per plan` :
    `${amount(gpuHours)} GPU-h`);
  if (perDay !== null) parts.push(`${used !== null ? amount(used) : '?'} of ${perDay} today`);
  return { text: parts.join(' · '), overPlan: b?.over_plan ?? false, overDay: b?.over_day ?? false };
}

/** What a person types to confirm a plan over the per-plan budget: the estimate rounded up to hundredths, so it is
 * never below the estimate HPC compares it with (`submit` accepts a confirmation at or above the estimate). */
export function confirmAmount(gpuHours: number): number {
  return Math.ceil(gpuHours * 100 - 1e-9) / 100;
}

/** Whether HPC refused a submit for the per-plan limit (the only refusal a typed confirmation lifts). */
export function isPerPlanRefusal(e: { code?: string; message?: string; data?: unknown } | null | undefined): boolean {
  if (!e || e.code !== 'over_budget') return false;
  return (e.data as { kind?: string } | undefined)?.kind === 'per_plan';
}
