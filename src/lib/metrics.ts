// training_log.csv columns and rows: headline columns for the chart, per-variable columns for the table.

import type { Metrics, RunSnapshot } from '../api/types.gen';
import { toNum } from './format';

export type Row = Record<string, unknown>;

/** Columns the chart and cards need; everything else is fetched only for the per-variable table (DESIGN §5.5). */
export const HEADLINE = ['epoch', 'train_loss', 'valid_loss', 'lr'];

/** `valid_rmse/ERA5/prognostic/3d/temperature` → its parts. */
export interface VarColumn {
  column: string;
  split: string; // train | valid
  metric: string; // rmse, mae, acc, ...
  source: string; // ERA5
  group: string; // prognostic | diagnostic | ...
  dim: string; // 3d | 2d
  name: string; // temperature
}

export function parseVarColumn(column: string): VarColumn | null {
  const parts = column.split('/');
  if (parts.length < 3) return null;
  const head = parts[0] ?? '';
  const us = head.indexOf('_');
  if (us <= 0) return null;
  const name = parts[parts.length - 1] ?? '';
  const middle = parts.slice(1, -1);
  return {
    column,
    split: head.slice(0, us),
    metric: head.slice(us + 1),
    source: middle[0] ?? '',
    group: middle[1] ?? '',
    dim: middle[2] ?? '',
    name,
  };
}

/** The per-variable columns to show: validation ones when present, else training ones; one metric (rmse first). */
export function perVarColumns(columns: string[]): VarColumn[] {
  const all = columns.map(parseVarColumn).filter((c): c is VarColumn => c !== null);
  if (!all.length) return [];
  const split = all.some((c) => c.split === 'valid') ? 'valid' : all[0]!.split;
  const ofSplit = all.filter((c) => c.split === split);
  const metric = ofSplit.some((c) => c.metric === 'rmse') ? 'rmse' : ofSplit[0]!.metric;
  return ofSplit.filter((c) => c.metric === metric);
}

/** The validation twins of the trainer's `metrics.schema` columns (train_rmse/... → valid_rmse/...). */
export function validTwins(schema: string[]): string[] {
  return schema.map((c) => c.replace(/^train_/, 'valid_'));
}

export function rowsOf(m: Pick<Metrics, 'columns' | 'rows'>): Row[] {
  return m.rows.map((r) => {
    const o: Row = {};
    m.columns.forEach((c, i) => {
      o[c] = r[i];
    });
    return o;
  });
}

export function epochOf(row: Row): number | null {
  const e = toNum(row.epoch);
  return e === null || Number.isNaN(e) ? null : e;
}

/** Merge new epoch rows into `rows` (by epoch), keeping epoch order. Rows without an epoch are appended. */
export function mergeRows(rows: Row[], incoming: Row[]): Row[] {
  const byEpoch = new Map<number, Row>();
  const loose: Row[] = [];
  for (const r of [...rows, ...incoming]) {
    const e = epochOf(r);
    if (e === null) loose.push(r);
    else byEpoch.set(e, { ...(byEpoch.get(e) ?? {}), ...r });
  }
  return [...[...byEpoch.entries()].sort((a, b) => a[0] - b[0]).map(([, r]) => r), ...loose];
}

/** Short, familiar names for common ERA5 variables; anything else keeps its own name. */
const SHORT: Record<string, string> = {
  temperature: 'T',
  u_component_of_wind: 'U',
  v_component_of_wind: 'V',
  specific_humidity: 'Q',
  geopotential: 'Z',
  '2m_temperature': '2T',
  t2m: '2T',
  surface_pressure: 'SP',
  mean_sea_level_pressure: 'MSLP',
  total_precipitation: 'TP',
  '10m_u_component_of_wind': 'U10',
  '10m_v_component_of_wind': 'V10',
};

export function shortName(name: string): string | null {
  return SHORT[name] ?? null;
}

/** The best (lowest) finite value of `column` and its row. */
export function bestRow(rows: Row[], column: string): { row: Row; value: number } | null {
  let best: { row: Row; value: number } | null = null;
  for (const row of rows) {
    const v = toNum(row[column]);
    if (v === null || !Number.isFinite(v)) continue;
    if (!best || v < best.value) best = { row, value: v };
  }
  return best;
}

/** A train run's loss over its last epochs, for a sparkline: the snapshot carries it (DESIGN §9 gap 12), so the
 * All experiments table needs no metrics reads. `last` is the newest value, the one `latest_epoch` has. */
export function lossTail(run: RunSnapshot | null): { metric: string; values: (number | null)[]; last: number | null } | null {
  const t = run?.epoch_tail;
  if (!t || !t.values.length) return null;
  const values = t.values.map((v) => toNum(v));
  return { metric: t.metric, values, last: values[values.length - 1] ?? null };
}
