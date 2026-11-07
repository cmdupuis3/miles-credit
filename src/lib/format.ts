// Numbers, times and paths, formatted the same way everywhere.

/** A number from the API. Floats may arrive as "NaN" / "Infinity" / "-Infinity" (CONTRACTS A1.15); CSV cells may be
 * numeric strings or empty. */
export function toNum(v: unknown): number | null {
  if (typeof v === 'number') return v;
  if (typeof v !== 'string') return null;
  if (v === 'NaN') return NaN;
  if (v === 'Infinity') return Infinity;
  if (v === '-Infinity') return -Infinity;
  const s = v.trim();
  if (s === '') return null;
  const n = Number(s);
  return Number.isNaN(n) ? null : n;
}

export function isFiniteNum(v: unknown): v is number {
  return typeof v === 'number' && Number.isFinite(v);
}

/** Three significant digits, as the sketch shows metrics: 0.453, 1.60, 24.4, 61.1, 1240. */
export function sig(v: unknown, digits = 3): string {
  const n = toNum(v);
  if (n === null) return '—';
  if (Number.isNaN(n)) return 'NaN';
  if (!Number.isFinite(n)) return n > 0 ? '∞' : '−∞';
  if (n === 0) return '0';
  const a = Math.abs(n);
  if (a >= 10 ** digits) return Math.round(n).toLocaleString('en-US');
  if (a < 1e-3) return n.toExponential(digits - 1);
  return n.toPrecision(digits);
}

/** Up to three significant digits without trailing zeros, for amounts: 0.17, 12, 24.4 (GPU-hours). */
export function amount(v: unknown): string {
  const n = toNum(v);
  if (n === null || !Number.isFinite(n)) return sig(n);
  return Math.abs(n) >= 1000 ? Math.round(n).toLocaleString('en-US') : String(Number(n.toPrecision(3)));
}

/** A learning rate or other small number: 3.1e-4. */
export function sci(v: unknown): string {
  const n = toNum(v);
  if (n === null) return '—';
  if (!Number.isFinite(n)) return sig(n);
  return n === 0 ? '0' : n.toExponential(1).replace('e-', 'e−');
}

export function pct(part: number, whole: number): number {
  if (!whole) return 0;
  return Math.max(0, Math.min(100, (100 * part) / whole));
}

/** "5 s", "4 min", "1 h 52 min", "4.7 days". */
export function duration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return '—';
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min`;
  const h = Math.floor(s / 3600);
  if (h < 48) {
    const rm = Math.round((s - h * 3600) / 60);
    return rm ? `${h} h ${rm} min` : `${h} h`;
  }
  return `${(s / 86400).toFixed(1)} days`;
}

export function parseTime(v: string | number | Date | null | undefined): number | null {
  if (v === null || v === undefined || v === '') return null;
  if (v instanceof Date) return v.getTime();
  if (typeof v === 'number') return v < 1e12 ? v * 1000 : v; // unix seconds or ms
  const t = Date.parse(v);
  return Number.isNaN(t) ? null : t;
}

/** "12 s ago", "4 min ago", "4.7 days ago". */
export function ago(v: string | number | Date | null | undefined, now = Date.now()): string {
  const t = parseTime(v);
  if (t === null) return 'never';
  const s = (now - t) / 1000;
  if (s < 2) return 'just now';
  return `${duration(s)} ago`;
}

/** "in 47 min" / "4 min ago". */
export function relative(v: string | number | null | undefined, now = Date.now()): string {
  const t = parseTime(v);
  if (t === null) return '—';
  const s = (t - now) / 1000;
  return s >= 0 ? `in ${duration(s)}` : `${duration(-s)} ago`;
}

/** Local wall-clock time: "12:04:31". */
export function clockTime(v: string | number | null | undefined, seconds = true): string {
  const t = parseTime(v);
  if (t === null) return '—';
  return new Date(t).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit',
    second: seconds ? '2-digit' : undefined });
}

/** "09:07 UTC", with the date when it isn't today (UTC). */
export function utcTime(v: string | number | null | undefined, now = Date.now()): string {
  const t = parseTime(v);
  if (t === null) return '—';
  const d = new Date(t);
  const hm = d.toISOString().slice(11, 16);
  const sameDay = d.toISOString().slice(0, 10) === new Date(now).toISOString().slice(0, 10);
  return sameDay ? `${hm} UTC` : `${d.toISOString().slice(5, 10)} ${hm} UTC`;
}

/** "Nov 4, 12:04". */
export function dateTime(v: string | number | null | undefined): string {
  const t = parseTime(v);
  if (t === null) return '—';
  return new Date(t).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    hour12: false });
}

/** Scheduler walltime "07:12:33" (or "1-02:03:04") → seconds. */
export function parseHms(v: string | null | undefined): number | null {
  if (!v) return null;
  const m = /^(?:(\d+)[-:](?=\d+:\d+:\d+))?(\d+):(\d+)(?::(\d+))?$/.exec(v.trim());
  if (!m) return null;
  const [, d, a, b, c] = m;
  const days = d ? Number(d) : 0;
  return c !== undefined
    ? days * 86400 + Number(a) * 3600 + Number(b) * 60 + Number(c)
    : days * 86400 + Number(a) * 60 + Number(b);
}

/** Seconds → "07:12". */
export function hm(seconds: number | null): string {
  if (seconds === null) return '—';
  const s = Math.max(0, Math.round(seconds));
  return `${String(Math.floor(s / 3600)).padStart(2, '0')}:${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}`;
}

export function bytes(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—';
  if (n < 1024) return `${n} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v < 10 ? v.toFixed(1) : Math.round(v)} ${units[i]}`;
}

export function basename(p: string | null | undefined): string {
  if (!p) return '';
  const t = p.replace(/\/+$/, '');
  return t.slice(t.lastIndexOf('/') + 1);
}

export function dirname(p: string): string {
  const t = p.replace(/\/+$/, '');
  const i = t.lastIndexOf('/');
  return i <= 0 ? '/' : t.slice(0, i);
}

/** `p` relative to `root`, when it is inside it. */
export function relTo(p: string, root: string | null | undefined): string {
  if (!root) return p;
  const r = root.replace(/\/+$/, '') + '/';
  return p.startsWith(r) ? p.slice(r.length) : p;
}

export function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** Quote one shell word when it needs it, for the CLI lines the GUI builds itself. */
export function shq(s: string): string {
  return /^[\w@%+=:,./-]+$/.test(s) ? s : `'${s.replaceAll("'", "'\\''")}'`;
}
