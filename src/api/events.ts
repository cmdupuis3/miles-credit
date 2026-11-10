// `GET /events`: the studio's SSE stream of LocalEvents (CONTRACTS "Local events"). The browser's EventSource
// reconnects on its own and replays from Last-Event-ID; when the stream closes for good (the studio restarted, the
// session ended) this reopens it from the last seq seen, so nothing is missed or repeated.

import { withQuery } from './client';
import type { LocalEvent } from './types.gen';

export type StreamStatus = 'connecting' | 'open' | 'reconnecting' | 'closed';

export interface StreamOptions {
  runs?: string[];
  types?: string[];
  /** Replay events with seq > after first. */
  after?: number;
}

export interface Stream {
  close(): void;
  /** The last seq delivered. */
  readonly lastSeq: number;
}

const RETRY_MS = 5000;

export function openStream(
  opts: StreamOptions,
  onEvent: (ev: LocalEvent) => void,
  onStatus: (s: StreamStatus, detail?: string) => void = () => {},
): Stream {
  let es: EventSource | null = null;
  let lastSeq = opts.after ?? 0;
  let closed = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const connect = () => {
    if (closed) return;
    onStatus(es ? 'reconnecting' : 'connecting');
    const url = withQuery('/events', {
      runs: opts.runs?.length ? opts.runs : undefined,
      types: opts.types?.length ? opts.types : undefined,
      after: lastSeq || undefined,
    });
    const src = new EventSource(url, { withCredentials: true });
    es = src;
    src.onopen = () => onStatus('open');
    src.onmessage = (m: MessageEvent<string>) => {
      let ev: LocalEvent;
      try {
        ev = JSON.parse(m.data) as LocalEvent;
      } catch {
        return;
      }
      if (typeof ev.seq === 'number') {
        if (ev.seq <= lastSeq) return; // a replay after reconnecting may repeat
        lastSeq = ev.seq;
      }
      onEvent(ev);
    };
    src.onerror = (e: Event) => {
      if (closed) return;
      if (e instanceof MessageEvent && typeof e.data === 'string') {
        // `event: error` from the studio: the subscription itself failed (e.g. an unknown run).
        let msg = 'The event stream failed.';
        try {
          msg = (JSON.parse(e.data) as { message?: string }).message ?? msg;
        } catch { /* keep the generic text */ }
        onStatus('reconnecting', msg);
      }
      if (src.readyState === EventSource.CLOSED) {
        onStatus('closed');
        clearTimeout(timer);
        timer = setTimeout(connect, RETRY_MS);
      } else {
        onStatus('reconnecting');
      }
    };
  };

  connect();
  return {
    close() {
      closed = true;
      clearTimeout(timer);
      es?.close();
    },
    get lastSeq() {
      return lastSeq;
    },
  };
}
