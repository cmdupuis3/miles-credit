// A uPlot line chart themed from the CSS tokens, with the Monitor's two annotations: a best-epoch marker and a
// shaded "not run yet" region. uPlot ships with the GUI (no runtime fetch) and styles through the CSSOM, which the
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
  height?: number;
  /** A vertical marker, e.g. the best epoch. */
  marker?: { x: number; label: string } | null;
  /** A shaded x-range, e.g. epochs not run yet. */
  shade?: { from: number; to: number; label: string } | null;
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
    const sunk = cssVar('--sunk');
    const font = `11px ${cssVar('--f-ui', 'sans-serif')}`;
    const opts: Options = {
      width: Math.max(200, el.clientWidth),
      height: p.height ?? 260,
      legend: { show: false },
      cursor: { drag: { x: true, y: false }, points: { size: 6 } },
      scales: {
        x: { time: false, range: (_u, min, max) => [props.current.xMin ?? min, props.current.xMax ?? max] },
        y: p.yLog ? { distr: 3 } : {},
      },
      axes: [
        { stroke: faint, grid: { stroke: grid, width: 1 }, ticks: { stroke: grid, width: 1 }, font, gap: 4,
          values: (_u, vals) => vals.map((v) => (props.current.formatX ? props.current.formatX(v) : String(v))) },
        { stroke: faint, grid: { stroke: grid, width: 1 }, ticks: { stroke: grid, width: 1 }, font, size: 52 },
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
        drawClear: [
          (u: uPlot) => {
            const sh = props.current.shade;
            if (!sh || sh.to <= sh.from) return;
            const { ctx } = u;
            const l = u.valToPos(sh.from, 'x', true);
            const r = u.valToPos(sh.to, 'x', true);
            const { top, height } = u.bbox;
            ctx.save();
            ctx.fillStyle = sunk;
            ctx.fillRect(l, top, r - l, height);
            ctx.restore();
          },
        ],
        draw: [
          (u: uPlot) => {
            const { ctx } = u;
            const { top, height, left, width } = u.bbox;
            const sh = props.current.shade;
            const dpr = devicePixelRatio || 1;
            ctx.save();
            ctx.font = `${11 * dpr}px ${cssVar('--f-ui', 'sans-serif')}`;
            if (sh && sh.to > sh.from) {
              const l = Math.max(left, u.valToPos(sh.from, 'x', true));
              const r = Math.min(left + width, u.valToPos(sh.to, 'x', true));
              if (r - l > 80 * dpr) {
                ctx.fillStyle = faint;
                ctx.textAlign = 'center';
                ctx.fillText(sh.label, (l + r) / 2, top + height / 2);
              }
            }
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
  }, [p.data, p.xMin, p.xMax, p.marker?.x, p.shade?.from, p.shade?.to]);

  return (
    <div class="chart">
      <div class="src" aria-live="off">{readout ?? ' '}</div>
      <div ref={box} role="img" aria-label={p.ariaLabel} />
    </div>
  );
}
