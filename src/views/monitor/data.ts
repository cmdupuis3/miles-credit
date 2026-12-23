// The Monitor's data: epoch rows (training_log.csv), in-epoch progress, and per-variable series. Each is fetched once
// from the studio, then kept current from the run's live events.

import { useEffect, useRef, useState } from 'preact/hooks';
import { api } from '../../api/client';
import type { LocalEvent, Metrics, RunSnapshot } from '../../api/types.gen';
import { parseTime, toNum } from '../../lib/format';
import {
  epochOf, HEADLINE, mergeRows, perVarColumns, rowsOf, validTwins, type Row, type VarColumn,
} from '../../lib/metrics';
import type { RunFeed } from '../../state/feed';

function csvEventRows(ev: LocalEvent): { rows: Row[]; reset: boolean } {
  const cols = (ev.data.columns as string[] | undefined) ?? [];
  const raw = (ev.data.rows as unknown[][] | undefined) ?? [];
  return { rows: rowsOf({ columns: cols, rows: raw }), reset: Boolean(ev.data.reset) };
}

function maxEpoch(rows: Row[]): number {
  let m = -1;
  for (const r of rows) {
    const e = epochOf(r);
    if (e !== null && e > m) m = e;
  }
  return m;
}

/** Headline epoch rows, kept current from train.epoch / csv.rows, refetched if the snapshot gets ahead. */
export function useEpochRows(run: RunSnapshot, feed: RunFeed): { rows: Row[]; loading: boolean; error: unknown } {
  const [rows, setRows] = useState<Row[]>([]);
  const [loading, setLoading] = useState(run.kind === 'train');
  const [error, setError] = useState<unknown>(null);
  const [nonce, setNonce] = useState(0);
  const latest = toNum(run.latest_epoch?.epoch);

  useEffect(() => {
    if (run.kind !== 'train') return;
    const ac = new AbortController();
    api.metrics(run.run_id, { source: 'epoch', columns: HEADLINE, max_age_s: 60 }, ac.signal).then(
      (m) => {
        setRows((cur) => mergeRows(rowsOf(m), cur));
        setError(null);
        setLoading(false);
      },
      (e) => {
        if ((e as Error).name === 'AbortError') return;
        setError(e);
        setLoading(false);
      },
    );
    return () => ac.abort();
  }, [run.run_id, nonce]);

  useEffect(() => {
    if (latest !== null && !loading && latest > maxEpoch(rows)) setNonce((n) => n + 1);
  }, [latest]);

  useEffect(() => {
    const offEpoch = feed.on('train.epoch', (ev) => {
      const row = ev.data.row as Row | undefined;
      if (row) setRows((cur) => mergeRows(cur, [{ epoch: ev.data.epoch, ...row }]));
    });
    const offCsv = feed.on('csv.rows', (ev) => {
      const { rows: incoming, reset } = csvEventRows(ev);
      setRows((cur) => mergeRows(reset ? [] : cur, incoming));
    });
    return () => {
      offEpoch();
      offCsv();
    };
  }, [feed]);

  return { rows, loading, error };
}

export interface LiveProgress {
  epoch: number | null;
  batch: number | null;
  batches: number | null;
  loss: number | null;
  lossEpoch: number | null;
  lr: number | null;
  gradNorm: number | null;
  /** batches per second, measured from the last two events */
  rate: number | null;
  etaS: number | null;
  /** ms epoch when this was measured */
  at: number | null;
  source: string;
}

function fromSnapshot(run: RunSnapshot): LiveProgress | null {
  const p = run.progress;
  if (!p) return null;
  return {
    epoch: p.epoch, batch: p.batch, batches: p.batches, loss: toNum(p.loss), lossEpoch: toNum(p.loss_epoch),
    lr: toNum(p.lr), gradNorm: toNum(p.grad_norm), rate: null, etaS: toNum(p.eta_epoch_s),
    at: parseTime(p.updated_at), source: p.source,
  };
}

/** A train.progress event's loss: its window mean when it carries one, else the plain value. */
function progressLoss(d: Record<string, unknown>): number | null {
  const loss = d.loss as { mean?: unknown } | number | undefined;
  return typeof loss === 'object' && loss !== null ? toNum(loss.mean) : toNum(loss);
}

/** The epoch in progress: from the snapshot, then from each train.progress event. */
export function useLiveProgress(run: RunSnapshot, feed: RunFeed): LiveProgress | null {
  const [p, setP] = useState<LiveProgress | null>(() => fromSnapshot(run));
  const prev = useRef<{ epoch: number; batch: number; t: number } | null>(null);
  const snapStamp = run.progress?.updated_at ?? null;

  useEffect(() => {
    const snap = fromSnapshot(run);
    setP((cur) => (!cur || (snap?.at ?? 0) > (cur.at ?? 0) ? snap : cur));
  }, [snapStamp]);

  useEffect(() => feed.on('train.progress', (ev) => {
    const d = ev.data as Record<string, unknown>;
    const epoch = toNum(d.epoch);
    const batch = toNum(d.batch);
    const batches = toNum(d.batches);
    const t = parseTime(ev.ts) ?? Date.now();
    let rate: number | null = null;
    const last = prev.current;
    if (last && epoch !== null && batch !== null && last.epoch === epoch && batch > last.batch && t > last.t) {
      rate = (batch - last.batch) / ((t - last.t) / 1000);
    }
    if (epoch !== null && batch !== null) prev.current = { epoch, batch, t };
    setP((cur) => {
      const r = rate ?? (cur && cur.epoch === epoch ? cur.rate : null);
      return {
        epoch, batch, batches,
        loss: progressLoss(d),
        lossEpoch: toNum(d.loss_epoch),
        lr: toNum(d.lr),
        gradNorm: toNum(d.grad_norm),
        rate: r,
        etaS: r && batches !== null && batch !== null ? (batches - batch) / r : null,
        at: t,
        source: 'events',
      };
    });
  }), [feed]);

  return p;
}

/** In-epoch points for the chart: x = epoch + batch / batches (so epoch e ends at x = e + 1, where its CSV row is
 * plotted), y = the window mean of the loss, and lr. */
export interface ProgressPoints {
  x: number[];
  loss: (number | null)[];
  lr: (number | null)[];
}

function pointsFrom(m: Metrics): ProgressPoints {
  const f = m.fields;
  const out: ProgressPoints = { x: [], loss: [], lr: [] };
  const n = m.t.length;
  for (let i = 0; i < n; i++) {
    const e0 = toNum(f.epoch?.min?.[i]);
    const e1 = toNum(f.epoch?.max?.[i]);
    const b = toNum(f.batch?.mean?.[i]);
    const bs = toNum(f.batches?.max?.[i]);
    if (e0 === null || e1 === null || e0 !== e1 || b === null || !bs) continue; // a bucket across an epoch boundary
    const x = e0 + Math.min(1, b / bs);
    if (out.x.length && x <= out.x[out.x.length - 1]!) continue;
    out.x.push(x);
    out.loss.push(toNum(f['loss.mean']?.mean?.[i]));
    out.lr.push(toNum(f.lr?.mean?.[i]));
  }
  return out;
}

export function useProgressPoints(run: RunSnapshot, feed: RunFeed): ProgressPoints {
  const [pts, setPts] = useState<ProgressPoints>({ x: [], loss: [], lr: [] });
  useEffect(() => {
    if (run.kind !== 'train') return;
    const ac = new AbortController();
    api.metrics(run.run_id, { source: 'progress', columns: ['loss.mean', 'lr', 'epoch', 'batch', 'batches'],
      buckets: 1500, max_age_s: 60 }, ac.signal).then((m) => {
      const hist = pointsFrom(m);
      setPts((cur) => {
        // keep live points newer than the history
        const lastX = hist.x[hist.x.length - 1] ?? -1;
        const keep = cur.x.map((_x, i) => i).filter((i) => cur.x[i]! > lastX);
        return {
          x: [...hist.x, ...keep.map((i) => cur.x[i]!)],
          loss: [...hist.loss, ...keep.map((i) => cur.loss[i]!)],
          lr: [...hist.lr, ...keep.map((i) => cur.lr[i]!)],
        };
      });
    }, () => { /* the progress line is optional: CREDIT without the EventSink has none */ });
    return () => ac.abort();
  }, [run.run_id]);

  useEffect(() => feed.on('train.progress', (ev) => {
    const d = ev.data as Record<string, unknown>;
    const e = toNum(d.epoch);
    const b = toNum(d.batch);
    const bs = toNum(d.batches);
    if (e === null || b === null || !bs) return;
    const x = e + Math.min(1, b / bs);
    const y = progressLoss(d);
    setPts((cur) => {
      if (cur.x.length && x <= cur.x[cur.x.length - 1]!) return cur;
      return { x: [...cur.x, x], loss: [...cur.loss, y], lr: [...cur.lr, toNum(d.lr)] };
    });
  }), [feed]);
  return pts;
}

export interface VarData {
  cols: VarColumn[];
  rows: Row[];
  /** The trainer's running means, aligned to `schema` (train.vars). */
  live: { schema: string[]; values: (number | null)[]; at: number } | null;
  loading: boolean;
  error: unknown;
}

/** Per-variable columns: named by the trainer's metrics.schema when there is one; fetched only for this table. */
export function useVarRows(run: RunSnapshot, feed: RunFeed): VarData {
  const [cols, setCols] = useState<VarColumn[]>([]);
  const [rows, setRows] = useState<Row[]>([]);
  const [live, setLive] = useState<VarData['live']>(null);
  const [loading, setLoading] = useState(run.kind === 'train');
  const [error, setError] = useState<unknown>(null);
  const schema = useRef<string[]>([]);
  const [nonce, setNonce] = useState(0);
  const latest = toNum(run.latest_epoch?.epoch);

  useEffect(() => {
    if (run.kind !== 'train') return;
    let active = true;
    (async () => {
      try {
        const evs = await api.runEvents(run.run_id, { types: ['metrics.schema'], limit: 500 });
        const last = evs.events[evs.events.length - 1];
        const sc = (last?.data.columns as string[] | undefined) ?? [];
        if (sc.length) schema.current = sc;
        const columns = sc.length ? ['epoch', ...validTwins(sc), ...sc] : undefined;
        const m = await api.metrics(run.run_id, { source: 'epoch', columns, max_age_s: 60 });
        if (!active) return;
        setCols(perVarColumns(m.columns));
        setRows(rowsOf(m));
        setError(null);
      } catch (e) {
        if (active) setError(e);
      }
      if (active) setLoading(false);
    })();
    return () => {
      active = false;
    };
  }, [run.run_id, nonce]);

  useEffect(() => {
    if (latest !== null && !loading && latest > maxEpoch(rows)) setNonce((n) => n + 1);
  }, [latest]);

  useEffect(() => {
    const offs = [
      feed.on('metrics.schema', (ev) => {
        schema.current = (ev.data.columns as string[] | undefined) ?? [];
      }),
      feed.on('train.vars', (ev) => {
        const values = ((ev.data.values as unknown[] | undefined) ?? []).map(toNum);
        if (schema.current.length) setLive({ schema: schema.current, values, at: parseTime(ev.ts) ?? Date.now() });
      }),
      feed.on('train.epoch', (ev) => {
        const row = ev.data.row as Row | undefined;
        if (!row) return;
        setRows((cur) => mergeRows(cur, [{ epoch: ev.data.epoch, ...row }]));
        setCols((cur) => (cur.length ? cur : perVarColumns(Object.keys(row))));
      }),
    ];
    return () => offs.forEach((off) => off());
  }, [feed]);

  return { cols, rows, live, loading, error };
}

// ---------------------------------------------------------------------------
// Numbers for the cards
// ---------------------------------------------------------------------------

export interface Trend {
  dir: 'falling' | 'rising' | 'flat';
  /** The fitted change across the window, in % of the fitted start. */
  pct: number;
  /** How many epochs the trend is over. */
  n: number;
}

/** The trend of the last `n` values (a least-squares line, oldest first). A change that isn't clear of the
 * epoch-to-epoch scatter (|slope| under twice its standard error) or under 0.5 % is flat, so normal noise isn't
 * flagged. Null with fewer than three values. */
export function lossTrend(values: (number | null | undefined)[], n = 5): Trend | null {
  const ys = values.filter((v): v is number => typeof v === 'number' && Number.isFinite(v)).slice(-n);
  const k = ys.length;
  if (k < 3) return null;
  const mx = (k - 1) / 2;
  const my = ys.reduce((a, b) => a + b, 0) / k;
  let sxx = 0;
  let sxy = 0;
  for (let i = 0; i < k; i++) {
    sxx += (i - mx) ** 2;
    sxy += (i - mx) * (ys[i]! - my);
  }
  const slope = sxy / sxx;
  const start = my - slope * mx;
  let ss = 0;
  for (let i = 0; i < k; i++) ss += (ys[i]! - (start + slope * i)) ** 2;
  const se = Math.sqrt(ss / (k - 2) / sxx);
  const pct = start !== 0 ? (100 * slope * (k - 1)) / Math.abs(start) : 0;
  const clear = Math.abs(slope) > 2 * se && Math.abs(pct) >= 0.5;
  return { dir: !clear ? 'flat' : slope < 0 ? 'falling' : 'rising', pct, n: k };
}

export interface TimeLeft {
  seconds: number;
  /** How it was worked out, for a tooltip. */
  basis: string;
}

/** Wall time left for the whole run while it trains: the rest of the epoch in progress, then the epochs after it at
 * the seconds per epoch of finished jobs that ran their whole share (walltime used ÷ epochs per job, so validation
 * and start-up are counted), else of the epoch in progress (elapsed + remaining, which leaves validation out). Queue
 * waits between jobs aren't counted. Null when there is no honest basis. */
export function runTimeLeft(run: RunSnapshot, done: number, live: LiveProgress | null, etaS: number | null):
  TimeLeft | null {
  const total = run.epochs_total;
  if (run.state !== 'running' || !total || done >= total) return null;
  const frac = live && live.batch !== null && live.batches ? Math.min(1, live.batch / live.batches) : null;
  const per = run.epochs_per_job;
  let perEpoch: number | null = null;
  let basis = '';
  if (per) {
    const full = run.jobs.map((j) => (j.state === 'finished' && j.exit_status === 0 && !j.walltime_exceeded
      ? toNum(j.walltime_used_s) : null)).filter((s): s is number => s !== null && s > 0);
    if (full.length) {
      perEpoch = full.reduce((a, b) => a + b, 0) / full.length / per;
      basis = `at the pace of the finished job${full.length === 1 ? '' : 's'} (walltime ÷ ${per} epochs)`;
    }
  }
  if (perEpoch === null && frac !== null && frac >= 0.05 && frac < 1 && etaS !== null && etaS > 0) {
    perEpoch = etaS / (1 - frac);
    basis = 'at the pace of the epoch in progress (validation not counted)';
  }
  if (perEpoch === null) return null;
  const inEpoch = frac !== null ? 1 : 0;
  const current = frac === null ? 0 : etaS !== null ? etaS : (1 - frac) * perEpoch;
  const seconds = current + Math.max(0, total - done - inEpoch) * perEpoch;
  const moreJobs = run.jobs.some((j) => j.state === 'queued' || j.state === 'held');
  return { seconds, basis: `Estimated ${basis}${moreJobs ? '; time waiting in the queue between jobs isn\'t counted'
    : ''}.` };
}
