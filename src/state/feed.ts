// One run's live events, for the Monitor. Subscribing with `runs=<id>` is also what asks the studio to keep that run's
// follow channel open (ServiceAPI.subscribe), so points arrive about the emit interval + 1-2 s after the trainer
// writes them (credit-mcp DESIGN §5.5).

import { signal, type Signal } from '@preact/signals';
import { useEffect, useMemo } from 'preact/hooks';
import { openStream, type StreamStatus } from '../api/events';
import type { LocalEvent } from '../api/types.gen';

export const LIVE_TYPES = [
  'train.progress', 'train.vars', 'metrics.schema', 'train.epoch', 'csv.rows', 'log.appended', 'log.frame',
  'checkpoint.saved', 'train.stopped', 'job.started', 'job.exited', 'job.signaled', 'error', 'run.updated',
];

type Handler = (ev: LocalEvent) => void;

export class RunFeed {
  readonly status: Signal<StreamStatus> = signal('connecting');
  /** ms epoch of the newest event from HPC (not keepalives). */
  readonly lastEventAt: Signal<number | null> = signal(null);
  private handlers = new Map<string, Set<Handler>>();
  private stream: { close(): void } | null = null;

  constructor(readonly runId: string) {}

  start(): void {
    this.stream = openStream({ runs: [this.runId], types: LIVE_TYPES }, (ev) => this.dispatch(ev),
      (s) => { this.status.value = s; });
  }

  stop(): void {
    this.stream?.close();
    this.stream = null;
  }

  on(type: string, fn: Handler): () => void {
    let set = this.handlers.get(type);
    if (!set) this.handlers.set(type, (set = new Set()));
    set.add(fn);
    return () => set!.delete(fn);
  }

  private dispatch(ev: LocalEvent): void {
    if (ev.run_id && ev.run_id !== this.runId) return;
    if (ev.type !== 'run.updated') this.lastEventAt.value = Date.now();
    for (const fn of this.handlers.get(ev.type) ?? []) fn(ev);
    for (const fn of this.handlers.get('*') ?? []) fn(ev);
  }
}

/** A feed for `runId` while the component is mounted; none for runs that can't change any more. */
export function useRunFeed(runId: string, live: boolean): RunFeed {
  const feed = useMemo(() => new RunFeed(runId), [runId]);
  useEffect(() => {
    if (!live) {
      feed.status.value = 'closed';
      return;
    }
    feed.start();
    return () => feed.stop();
  }, [feed, live]);
  return feed;
}

/** Subscribe a handler for the component's lifetime. */
export function useFeedEvent(feed: RunFeed, type: string, fn: Handler, deps: unknown[] = []): void {
  useEffect(() => feed.on(type, fn), [feed, type, ...deps]);
}
