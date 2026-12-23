// A uPlot line chart themed from the CSS tokens, with the Monitor's best-epoch marker, an optional log y scale and a
// fitted y range. uPlot ships with the GUI (no runtime fetch) and styles through the CSSOM, which the
// studio's CSP allows.

import { useEffect, useRef, useState } from 'preact/hooks';
import uPlot, { type AlignedData, type Options } from 'uplot';
import 'uplot/dist/uPlot.min.css';

export interface SeriesSpec {
  label: string;
  /** A CSS custom property name, e.g. --s1. */
  color: string;
  width?: number;
  dash?: number[];
  alpha?: number;
  points?: boolean;
  format?: (v: number) => string;
}

export interface ChartProps {
  data: AlignedData;
  series: SeriesSpec[];
  xLabel?: string;
  xMin?: number;
  xMax?: number;
  yLog?: boolean;
  /** A fixed y range (e.g. fitted to the epochs after warm-up); values outside it are clipped. Default: the data's. */
  yRange?: [number, number] | null;
  height?: number;
  /** A vertical marker, e.g. the best epoch. */
  marker?: { x: number; label: string } | null;
  formatX?: (v: number) => string;
  ariaLabel: string;
}

function cssVar(name: string, fallback = '#888'): string {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}

function withAlpha(color: string, alpha: number): string {
  if (alpha >= 1) return color;
  const m = /^#([0-9a-f]{6})$/i.exec(color);
  if (!m) return color;
  const n = parseInt(m[1]!, 16);
  return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

/** A scale range with a little headroom; never empty, and positive on a log scale. */
function spread(lo: number | null, hi: number | null, log: boolean): [number, number] {
  if (lo === null || hi === null || !Number.isFinite(lo) || !Number.isFinite(hi)) return log ? [0.1, 10] : [0, 1];
  if (log) {
    const a = Math.max(lo, Number.MIN_VALUE);
    const b = Math.max(hi, a);
    const pad = b > a ? Math.pow(b / a, 0.06) : 1.25;
    return [a / pad, b * pad];
  }
  if (hi === lo) return [lo - 1, hi + 1];
  const pad = (hi - lo) * 0.04;
  return [lo - pad, hi + pad];
}

function niceStep(raw: number): number {
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  const m = raw / p;
  return (m <= 1.001 ? 1 : m <= 2.001 ? 2 : m <= 5.001 ? 5 : 10) * p;
}

/** Ticks for a log y axis: 1–9 × 10^k when the range holds a few of them, else evenly spaced ones (a range fitted
 * to 0.37–0.40 holds no 1–9 × 10^k at all). */
export function logTicks(min: number, max: number): number[] {
  if (!(min > 0) || !(max > min)) return [];
  const out: number[] = [];
  for (let k = Math.floor(Math.log10(min)); k <= Math.ceil(Math.log10(max)); k++) {
    for (let m = 1; m <= 9; m++) {
      const v = m * Math.pow(10, k);
      if (v >= min && v <= max) out.push(v);
    }
  }
  const lead = (v: number) => Math.round(v / Math.pow(10, Math.floor(Math.log10(v) + 1e-9)));
  if (out.length > 9) {
    const few = out.filter((v) => [1, 2, 5].includes(lead(v)));
    return few.length > 12 ? out.filter((v) => lead(v) === 1) : few;
  }
  if (out.length >= 3) return out;
  const step = niceStep((max - min) / 4);
  const ticks: number[] = [];
  for (let v = Math.ceil(min / step) * step; v <= max + step * 1e-9; v += step) ticks.push(v);
  return ticks;
}

/** Re-render charts when the colour scheme flips. */
function useScheme(): string {
  const q = typeof matchMedia === 'undefined' ? null : matchMedia('(prefers-color-scheme: dark)');
  const [dark, setDark] = useState(q?.matches ?? false);
  useEffect(() => {
    if (!q) return;
    const on = (e: MediaQueryListEvent) => setDark(e.matches);
    q.addEventListener('change', on);
    return () => q.removeEventListener('change', on);
  }, []);
  return dark ? 'dark' : 'light';
}

export function LineChart(p: ChartProps) {
  const box = useRef<HTMLDivElement>(null);
  const plot = useRef<uPlot | null>(null);
  const props = useRef(p);
  props.current = p;
  const [readout, setReadout] = useState<string | null>(null);
  const scheme = useScheme();
  const shape = `${p.series.map((s) => s.label + s.color).join('|')}|${p.yLog ? 'log' : 'lin'}|${scheme}`;

  // (Re)build when the series layout or theme changes.
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const grid = cssVar('--grid');
    const faint = cssVar('--faint');
    const ok = cssVar('--ok');
    const font = `11px ${cssVar('--f-ui', 'sans-serif')}`;
    const opts: Options = {
      width: Math.max(200, el.clientWidth),
      height: p.height ?? 260,
      legend: { show: false },
      cursor: { drag: { x: true, y: false }, points: { size: 6 } },
      scales: {
        x: {
          time: false,
          range: (_u, min, max) => {
            const lo = props.current.xMin ?? min;
            const hi = props.current.xMax ?? max;
            return lo === hi ? [lo - 1, hi + 1] : [lo, hi];
          },
        },
        y: {
          ...(p.yLog ? { distr: 3, log: 10 } : {}),
          range: (_u, min, max) => {
            const r = props.current.yRange;
            return r ? spread(r[0], r[1], Boolean(props.current.yLog)) : spread(min, max, Boolean(props.current.yLog));
          },
        },
      },
      axes: [
        { stroke: faint, grid: { stroke: grid, width: 1 }, ticks: { stroke: grid, width: 1 }, font, gap: 4,
          values: (_u, vals) => vals.map((v) => (props.current.formatX ? props.current.formatX(v) : String(v))) },
        { stroke: faint, grid: { stroke: grid, width: 1 }, ticks: { stroke: grid, width: 1 }, font, size: 52,
          ...(p.yLog ? {
            splits: (_u: uPlot, _ax: number, min: number, max: number) => logTicks(min, max),
            // uPlot's default log-axis filter blanks every tick but the decades (as null); ours are already chosen.
            filter: (_u: uPlot, splits: number[]) => splits,
            values: (_u: uPlot, vals: (number | null)[]) =>
              vals.map((v) => (v === null || v === undefined ? '' : String(Number(v.toPrecision(4))))),
          } : {}) },
      ],
      series: [
        { label: p.xLabel ?? 'x' },
        ...p.series.map((s) => {
          const c = withAlpha(cssVar(s.color), s.alpha ?? 1);
          return {
            label: s.label,
            stroke: c,
            width: s.width ?? 2,
            dash: s.dash,
            spanGaps: true,
            points: { show: s.points ?? false, size: 5, fill: c, stroke: c },
          };
        }),
      ],
      hooks: {
        draw: [
          (u: uPlot) => {
            const { ctx } = u;
            const { top, height, left, width } = u.bbox;
            const dpr = devicePixelRatio || 1;
            ctx.save();
            ctx.font = `${11 * dpr}px ${cssVar('--f-ui', 'sans-serif')}`;
            const m = props.current.marker;
            if (m) {
              const x = u.valToPos(m.x, 'x', true);
              if (x >= left && x <= left + width) {
                ctx.strokeStyle = ok;
                ctx.lineWidth = dpr;
                ctx.setLineDash([3 * dpr, 3 * dpr]);
                ctx.beginPath();
                ctx.moveTo(x, top);
                ctx.lineTo(x, top + height);
                ctx.stroke();
                ctx.setLineDash([]);
                ctx.fillStyle = ok;
                ctx.textAlign = x > left + width - 120 * dpr ? 'right' : 'left';
                ctx.fillText(m.label, x + (ctx.textAlign === 'right' ? -4 : 4) * dpr, top + 12 * dpr);
              }
            }
            ctx.restore();
          },
        ],
        setCursor: [
          (u: uPlot) => {
            const i = u.cursor.idx;
            if (i === null || i === undefined) {
              setReadout(null);
              return;
            }
            const cur = props.current;
            const xv = u.data[0][i];
            const parts = cur.series.map((s, k) => {
              const v = u.data[k + 1]?.[i];
              return v === null || v === undefined ? null : `${s.label} ${s.format ? s.format(v) : v.toPrecision(3)}`;
            }).filter(Boolean);
            if (xv === undefined || !parts.length) {
              setReadout(null);
              return;
            }
            setReadout(`${cur.xLabel ?? 'x'} ${cur.formatX ? cur.formatX(xv) : xv.toFixed(2)} · ${parts.join(' · ')}`);
          },
        ],
      },
    };
    const u = new uPlot(opts, props.current.data, el);
    plot.current = u;
    const ro = new ResizeObserver(() => {
      const w = el.clientWidth;
      if (w > 0 && Math.abs(w - u.width) > 1) u.setSize({ width: w, height: props.current.height ?? 260 });
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      u.destroy();
      plot.current = null;
    };
  }, [shape]);

  // New points: update in place.
  useEffect(() => {
    const u = plot.current;
    if (!u) return;
    u.setData(p.data, true);
    u.redraw(false, true);
  }, [p.data, p.xMin, p.xMax, p.marker?.x, p.yRange?.[0], p.yRange?.[1]]);

  return (
    <div class="chart">
      <div class="src" aria-live="off">{readout ?? ' '}</div>
      <div ref={box} role="img" aria-label={p.ariaLabel} />
    </div>
  );
}
