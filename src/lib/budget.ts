// The budget line shown with every plan (DESIGN §5.7). Budgets are enforced by `submit` on HPC; this only says
// where a plan stands, so the person sees it before HPC refuses.

import { amount } from './format';
import type { HostPolicy } from '../api/types.gen';

export interface BudgetLine {
  text: string;
  overPlan: boolean;
  overDay: boolean;
}

/** "0.17 of 50 GPU-h per plan · 12 of 200 today" (DESIGN §5.7). */
export function budgetLine(gpuHours: number | null, budgets: HostPolicy['budgets'] | null | undefined,
  used: number | null | undefined): BudgetLine | null {
  const perPlan = budgets?.max_gpu_hours_per_plan ?? null;
  const perDay = budgets?.max_gpu_hours_per_day ?? null;
  if (gpuHours === null && perPlan === null && perDay === null) return null;
  const parts: string[] = [];
  if (gpuHours !== null) parts.push(perPlan !== null ? `${amount(gpuHours)} of ${perPlan} GPU-h per plan` :
    `${amount(gpuHours)} GPU-h`);
  if (perDay !== null) parts.push(`${used !== null && used !== undefined ? amount(used) : '?'} of ${perDay} today`);
  return {
    text: parts.join(' · '),
    overPlan: gpuHours !== null && perPlan !== null && gpuHours > perPlan,
    overDay: gpuHours !== null && perDay !== null && (used ?? 0) + gpuHours > perDay,
  };
}

/** What a person types to confirm a plan over the per-plan budget: the estimate rounded up to hundredths, so it is
 * never below the estimate HPC compares it with (`submit` accepts a confirmation at or above the estimate). */
export function confirmAmount(gpuHours: number): number {
  return Math.ceil(gpuHours * 100 - 1e-9) / 100;
}

/** Whether HPC refused a submit for the per-plan limit (the only refusal a typed confirmation lifts). */
export function isPerPlanRefusal(e: { code?: string; message?: string; data?: unknown } | null | undefined): boolean {
  if (!e || e.code !== 'over_budget') return false;
  return (e.data as { kind?: string } | undefined)?.kind === 'per_plan' || /per-plan limit/.test(e.message ?? '');
}
