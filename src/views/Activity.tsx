// Activity (DESIGN §5.10): what the person and Claude did in the studio, newest first, from the studio's activity
// log. A line marks how far Claude has read: get_studio_context returns the person's entries above it.

import type { JSX } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import type { ActivityEntry, ActivityPage } from '../api/types.gen';
import { ErrorNote, Spinner } from '../components/ui';
import { clockTime, dateTime } from '../lib/format';
import { defaultTab } from '../lib/experiments';
import { href } from '../lib/router';
import { experiments } from '../state/store';

const POLL_MS = 10_000;

type Who = 'all' | 'user' | 'agent';

function day(at: string): string {
  return new Date(at).toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
}

function Entry({ e }: { e: ActivityEntry }) {
  const x = experiments.value.find((g) => (e.run_id && g.runs.some((r) => r.run_id === e.run_id)) ||
    (e.save_loc && g.saveLoc === e.save_loc));
  return (
    <li class={`act ${e.actor}`}>
      <time class="num small muted" dateTime={e.at} title={dateTime(e.at)}>{clockTime(e.at, false)}</time>
      <span class={`who ${e.actor}`}>{e.actor === 'user' ? 'You' : 'Claude'}</span>
      <span class="act-text">{e.text}{e.count > 1 ? <span class="faint"> ×{e.count}</span> : null}</span>
      {x ? <a class="small" href={href({ view: 'exp', key: x.key, tab: defaultTab(x) })}>{x.name}</a> : null}
    </li>
  );
}

export function Activity() {
  const [page, setPage] = useState<ActivityPage | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [who, setWho] = useState<Who>('all');
  const [views, setViews] = useState(true);

  useEffect(() => {
    let live = true;
    const load = () => api.activity({ limit: 300 }).then((p) => {
      if (live) {
        setPage(p);
        setError(null);
      }
    }, (e) => live && setError(e));
    void load();
    const t = setInterval(() => void load(), POLL_MS);
    return () => {
      live = false;
      clearInterval(t);
    };
  }, []);

  const seen = page?.seen_up_to ?? 0;
  const shown = (page?.entries ?? []).filter((e) => (who === 'all' || e.actor === who) && (views || e.kind !== 'view'));
  const unread = (page?.entries ?? []).filter((e) => e.actor === 'user' && e.id > seen).length;
  const rows: JSX.Element[] = [];
  let lastDay = '';
  let marked = false;
  for (const e of shown) {
    if (!marked && seen && e.id <= seen) {
      marked = true;
      rows.push(<li key="seen" class="act-seen small" role="separator">Claude has read everything you did below
        this line</li>);
    }
    const d = day(e.at);
    if (d !== lastDay) {
      lastDay = d;
      rows.push(<li key={`d-${e.id}`} class="act-day small faint">{d}</li>);
    }
    rows.push(<Entry key={e.id} e={e} />);
  }

  return (
    <section class="work" aria-labelledby="act-h">
      <div class="xhead">
        <div>
          <h1 id="act-h">Activity</h1>
          <p class="muted small">What you and Claude did in the studio. Claude reads your part with
            {' '}<code>get_studio_context</code>; {unread ? `${unread} of your entries ${unread === 1 ? 'is' : 'are'} new
            to it.` : seen ? 'it has read everything.' : "it hasn't read any yet."}</p>
        </div>
        <div class="row small">
          <label class="row">Show
            <select class="btn small" value={who}
              onChange={(ev) => setWho((ev.currentTarget as HTMLSelectElement).value as Who)}>
              <option value="all">everyone</option>
              <option value="user">you</option>
              <option value="agent">Claude</option>
            </select>
          </label>
          <label class="row"><input type="checkbox" checked={views}
            onChange={(ev) => setViews((ev.currentTarget as HTMLInputElement).checked)} /> page views</label>
        </div>
      </div>
      <ErrorNote error={error} />
      {!page && !error ? <p class="row muted"><Spinner /> Reading the log…</p> : null}
      {page && !shown.length ? <div class="empty">Nothing yet. What you do here, and what Claude does through its
        tools, shows up as it happens.</div> : null}
      {shown.length ? <ol class="panel act-list">{rows}</ol> : null}
    </section>
  );
}
