// Live log text.

/** The log read goes to HPC and can be ahead of the follow stream, so the first live appends may repeat its end.
 * Returns the part of `add` that isn't already at the end of `tail`, and what's left of the overlap window. */
export function dropOverlap(tail: string | null, add: string): { add: string; tail: string | null } {
  if (!tail || !add) return { add, tail };
  const at = tail.indexOf(add);
  if (at >= 0) return { add: '', tail: tail.slice(at + add.length) || null };
  for (let k = Math.min(tail.length, add.length, 8192); k > 0; k--) {
    if (tail.endsWith(add.slice(0, k))) return { add: add.slice(k), tail: null };
  }
  return { add, tail: null };
}

/** Where a log read ended: its cursor offset and file, and its last text for matching when offsets can't decide. */
export interface ReadMark {
  offset: number | null;
  path: string | null;
  tail: string | null;
}

/** A `log.appended` event's data: the text, and the byte range of the file it came from (CONTRACTS "Log offsets"). */
export interface Append {
  text: string;
  path?: unknown;
  start?: unknown;
  offset?: unknown;
}

/**
 * What of a streamed append to show after a log read (the read goes to HPC and can be ahead of the stream). By offset:
 * an append that ends at or before the read's offset is already shown; one that starts at or after it is new. Only an
 * append that straddles the read's end, or one without offsets (an older studio), is matched by text. Returns the
 * text to add, and the mark to keep (null once the stream has moved past the read).
 */
export function admitAppend(mark: ReadMark | null, ev: Append): { add: string; mark: ReadMark | null } {
  if (!mark) return { add: ev.text, mark: null };
  const end = typeof ev.offset === 'number' ? ev.offset : null;
  const start = typeof ev.start === 'number' ? ev.start : null;
  if (mark.offset !== null && mark.path !== null && ev.path === mark.path) {
    if (end !== null && end <= mark.offset) return { add: '', mark };
    if (start !== null && start >= mark.offset) return { add: ev.text, mark: null };
  }
  const d = dropOverlap(mark.tail, ev.text);
  return { add: d.add, mark: d.tail === null ? null : { ...mark, tail: d.tail } };
}

/** Split a log read's unfinished last line off its text (HPC includes it; the stream sends it once it's finished). */
export function splitUnfinished(text: string): { text: string; unfinished: string | null } {
  if (!text || text.endsWith('\n')) return { text, unfinished: null };
  const cut = text.lastIndexOf('\n') + 1;
  return { text: text.slice(0, cut), unfinished: text.slice(cut) || null };
}
