// Config editing in the browser (DESIGN §5.6): form and YAML changes become a short list of dotted-path edit ops,
// and the studio applies them to the file with comments, anchors and layout kept (credit_mcp/core/configedit.py).
// The browser parses YAML only to compare values (lib/yamlparse.ts); it never writes YAML that gets saved.

import type { EditOp } from '../api/types.gen';

export type Key = string | number;
export type Path = Key[];
type Obj = Record<string, unknown>;

export function isObj(v: unknown): v is Obj {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

/** `trainer.num_epoch`, with `.`, `[` and `\` in keys escaped the way configedit.parse_path reads them. */
export function pathString(path: Path): string {
  return path.map((k) => (typeof k === 'number' ? String(k) : k.replace(/[\\.[]/g, (c) => `\\${c}`))).join('.');
}

export function getAt(root: unknown, path: Path): unknown {
  let cur = root;
  for (const k of path) {
    if (typeof k === 'number' ? !Array.isArray(cur) : !isObj(cur)) return undefined;
    cur = (cur as Record<Key, unknown>)[k];
  }
  return cur;
}

/** A copy of `root` with `value` at `path` (intermediate mappings created). Untouched branches are shared. */
export function setAt(root: unknown, path: Path, value: unknown): unknown {
  if (!path.length) return value;
  const [k, ...rest] = path;
  if (typeof k === 'number') {
    const arr = Array.isArray(root) ? [...root] : [];
    arr[k] = setAt(arr[k], rest, value);
    return arr;
  }
  const obj: Obj = isObj(root) ? { ...root } : {};
  obj[k!] = setAt(obj[k!], rest, value);
  return obj;
}

export function deleteAt(root: unknown, path: Path): unknown {
  if (!path.length) return undefined;
  const [k, ...rest] = path;
  if (rest.length) {
    const child = (root as Record<Key, unknown> | null)?.[k!];
    if (child === undefined) return root;
    return setAt(root, [k!], deleteAt(child, rest));
  }
  if (Array.isArray(root) && typeof k === 'number') return root.filter((_, i) => i !== k);
  if (isObj(root) && typeof k === 'string') {
    const { [k]: _gone, ...keep } = root;
    return keep;
  }
  return root;
}

export function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (typeof a === 'number' && typeof b === 'number') return Number.isNaN(a) && Number.isNaN(b);
  if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((x, i) => deepEqual(x, b[i]));
  if (isObj(a) && isObj(b)) {
    const ka = Object.keys(a);
    return ka.length === Object.keys(b).length && ka.every((k) => k in b && deepEqual(a[k], b[k]));
  }
  return false;
}

/** configedit reads an all-digit path part as a list index, so a mapping key like `500` can't be addressed alone. */
const DIGITS = /^-?\d+$/;

/**
 * The smallest list of ops that turns `base` into `draft`: unchanged keys produce nothing (so their comments and
 * layout stay), changed scalars are `set`, removed keys are `delete`, and lists change element by element when they
 * keep or grow their length (so untouched items keep their notation).
 */
export function diffOps(base: unknown, draft: unknown, path: Path = []): EditOp[] {
  if (deepEqual(base, draft)) return [];
  const setWhole = (): EditOp[] => (path.length ? [{ op: 'set', path: pathString(path), value: draft ?? null }] : []);
  if (isObj(base) && isObj(draft)) {
    if (Object.keys({ ...base, ...draft }).some((k) => DIGITS.test(k))) return setWhole();
    const ops: EditOp[] = [];
    for (const k of Object.keys(base)) {
      if (!(k in draft)) ops.push({ op: 'delete', path: pathString([...path, k]), value: null });
    }
    for (const k of Object.keys(draft)) {
      ops.push(...(k in base ? diffOps(base[k], draft[k], [...path, k]) :
        [{ op: 'set' as const, path: pathString([...path, k]), value: draft[k] ?? null }]));
    }
    return ops;
  }
  if (Array.isArray(base) && Array.isArray(draft) && path.length && draft.length >= base.length) {
    const ops: EditOp[] = [];
    base.forEach((b, i) => ops.push(...diffOps(b, draft[i], [...path, i])));
    for (let i = base.length; i < draft.length; i++) ops.push({ op: 'set', path: pathString([...path, i]), value: draft[i] ?? null });
    return ops;
  }
  return setWhole();
}

/** Parse an op path back into keys (the inverse of pathString, as configedit.parse_path reads it). */
export function parsePath(s: string): Path {
  const out: Path = [];
  let cur = '';
  let escaped = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i]!;
    if (ch === '\\' && i + 1 < s.length) {
      cur += s[++i];
      escaped = true;
    } else if (ch === '.') {
      out.push(!escaped && DIGITS.test(cur) ? Number(cur) : cur);
      cur = '';
      escaped = false;
    } else cur += ch;
  }
  out.push(!escaped && DIGITS.test(cur) ? Number(cur) : cur);
  return out;
}

/** Apply set/delete ops to a parsed value (to carry edits over to a file that changed on HPC). */
export function applyOps(root: unknown, ops: EditOp[]): unknown {
  let cur = root;
  for (const o of ops) {
    const p = parsePath(o.path);
    cur = o.op === 'delete' ? deleteAt(cur, p) : setAt(cur, p, o.value);
  }
  return cur;
}

// ---------------------------------------------------------------------------
// Sections of the file text
// ---------------------------------------------------------------------------

export interface Section {
  key: string;
  /** 0-based line index of the `key:` line */
  start: number;
  /** exclusive */
  end: number;
}

/** Top-level keys and their line ranges. Comments and blanks before a key belong to the section above it. */
export function sections(text: string): Section[] {
  const lines = text.split('\n');
  const out: Section[] = [];
  lines.forEach((line, i) => {
    const m = /^([A-Za-z_][\w.-]*)\s*:/.exec(line);
    if (m) {
      const prev = out[out.length - 1];
      if (prev) prev.end = i;
      out.push({ key: m[1]!, start: i, end: lines.length });
    }
  });
  // Trailing blank lines and comment lines before the next key aren't part of the section's YAML.
  for (const s of out) {
    while (s.end > s.start + 1 && /^\s*(#.*)?$/.test(lines[s.end - 1]!)) s.end--;
  }
  return out;
}

export function sectionText(text: string, s: Section): string {
  return text.split('\n').slice(s.start, s.end).join('\n');
}

/** The file text with one section's lines replaced. */
export function spliceSection(text: string, s: Section, replacement: string): string {
  const lines = text.split('\n');
  return [...lines.slice(0, s.start), ...replacement.replace(/\n+$/, '').split('\n'), ...lines.slice(s.end)].join('\n');
}

/** Which top-level sections the ops touch. */
export function touchedSections(ops: EditOp[]): Set<string> {
  return new Set(ops.map((o) => String(parsePath(o.path)[0])));
}

// ---------------------------------------------------------------------------
// gen1 configs open read-only (DESIGN §5.6)
// ---------------------------------------------------------------------------

const GEN1_TRAINERS = new Set(['era5', 'era5-gen1', 'era5-ensemble', 'ensemble-gen1']);

export function isGen1(conf: unknown): boolean {
  if (!isObj(conf)) return false;
  const t = isObj(conf.trainer) ? conf.trainer.type : undefined;
  if (typeof t === 'string' && GEN1_TRAINERS.has(t)) return true;
  return isObj(conf.data) && !('source' in conf.data);
}
