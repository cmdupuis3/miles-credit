// The live log (DESIGN §5.5): the tail of a job's log plus the current tqdm frame, updated in place, about 12 lines
// tall until expanded. Text from HPC is data: it is rendered as text only, never as HTML, and never acted on.

import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { api } from '../../api/client';
import { report } from '../../state/report';
import type { RunSnapshot } from '../../api/types.gen';
import { Cli, ErrorNote, Spinner } from '../../components/ui';
import { shq } from '../../lib/format';
import { admitAppend, splitUnfinished, type ReadMark } from '../../lib/logs';
import type { RunFeed } from '../../state/feed';

const MAX_CHARS = 256 * 1024;
const TAIL = 65536;

function currentJobKey(run: RunSnapshot): string | null {
  const running = run.jobs.find((j) => j.state === 'running');
  if (running) return running.job_key;
  const started = [...run.jobs].reverse().find((j) => j.started_at || j.exec_host || j.state === 'finished');
  return started?.job_key ?? run.jobs[run.jobs.length - 1]?.job_key ?? null;
}

export function LiveLog({ run, feed, anchor, expanded: startExpanded = false }: {
  run: RunSnapshot;
  feed: RunFeed;
  anchor?: string;
  /** Start expanded (a failed run's log is the page). */
  expanded?: boolean;
}) {
  const auto = currentJobKey(run);
  const [expanded, setExpanded] = useState(startExpanded);
  useEffect(() => {
    if (startExpanded) setExpanded(true); // the run just failed
  }, [startExpanded]);
  const [jobKey, setJobKey] = useState<string | null>(null);
  const key = jobKey ?? auto;
  const [text, setText] = useState('');
  const [frame, setFrame] = useState<string | null>(null);
  const [path, setPath] = useState<string | null>(null);
  const [grep, setGrep] = useState('');
  const [q, setQ] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  /** Where the last read ended, until the stream has moved past it. */
  const mark = useRef<ReadMark | null>(null);
  /** The frame slot shows the read's unfinished last line; the append that finishes it replaces it. */
  const frameIsUnfinished = useRef(false);

  // Debounce the grep box.
  useEffect(() => {
    const t = setTimeout(() => setQ(grep.trim()), 400);
    return () => clearTimeout(t);
  }, [grep]);
  useEffect(() => {
    if (q) report('log.search', `Searched the log of ${run.run_id} for /${q}/`, { key: `grep:${run.run_id}`,
      run_id: run.run_id, host: run.host, data: { pattern: q } });
  }, [q]);

  useEffect(() => {
    if (!key && !run.jobs.length) {
      setLoading(false);
      return;
    }
    const ac = new AbortController();
    setLoading(true);
    api.logs(run.run_id, { job_key: key ?? undefined, tail_bytes: TAIL, grep: q || undefined }, ac.signal).then(
      (l) => {
        const { text: done, unfinished } = q ? { text: l.text, unfinished: null } : splitUnfinished(l.text);
        setText(done);
        mark.current = q ? null : { offset: l.offset, path: l.path, tail: done.slice(-16384) || null };
        frameIsUnfinished.current = !q && !l.current_frame && unfinished !== null;
        setFrame(q ? null : l.current_frame ?? unfinished);
        setPath(l.path);
        setError(null);
        setLoading(false);
        stick.current = true;
      },
      (e) => {
        if ((e as Error).name === 'AbortError') return;
        setError(e);
        setLoading(false);
      },
    );
    return () => ac.abort();
  }, [run.run_id, key, q]);

  useEffect(() => {
    let rx: RegExp | null = null;
    if (q) {
      try {
        rx = new RegExp(q);
      } catch {
        rx = null;
      }
    }
    const offA = feed.on('log.appended', (ev) => {
      if (key && ev.data.job_key !== key) return;
      const admitted = admitAppend(mark.current, { ...ev.data, text: String(ev.data.text ?? '') });
      mark.current = admitted.mark;
      let add = admitted.add;
      if (!add) return;
      if (frameIsUnfinished.current) {
        frameIsUnfinished.current = false;
        setFrame(null);
      }
      if (q) {
        if (!rx) return;
        add = add.split('\n').filter((line) => rx!.test(line)).map((l) => `${l}\n`).join('');
        if (!add) return;
      }
      setText((cur) => {
        const next = cur + add;
        return next.length > MAX_CHARS ? next.slice(next.indexOf('\n', next.length - MAX_CHARS) + 1) : next;
      });
    });
    const offF = feed.on('log.frame', (ev) => {
      if (q || (key && ev.data.job_key !== key)) return;
      setFrame(typeof ev.data.frame === 'string' ? ev.data.frame : null);
    });
    return () => {
      offA();
      offF();
    };
  }, [feed, key, q]);

  // Follow the end unless the person scrolled up.
  useLayoutEffect(() => {
    const el = box.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [text, frame, expanded]);

  const boxId = `${anchor ?? 'log'}-text`;
  return (
    <div class="panel" id={anchor} data-guide="panel:log">
      <div class="panel-h">
        <h2>Log</h2>
        <div class="logbar">
          {run.jobs.length > 1 ? (
            <select class="btn small" value={key ?? ''} aria-label="Job"
              onChange={(e) => setJobKey((e.currentTarget as HTMLSelectElement).value || null)}>
              {run.jobs.map((j) => (
                <option key={j.job_key} value={j.job_key}>job {j.index} · {j.job_id}{j.job_key === auto ? ' (current)'
                  : ''}</option>
              ))}
            </select>
          ) : null}
          <input type="search" placeholder="grep (regex)" value={grep} aria-label="Filter the log"
            onInput={(e) => setGrep((e.currentTarget as HTMLInputElement).value)} />
          {loading ? <Spinner label="Loading the log" /> : null}
          <button type="button" class="btn small ghost" aria-expanded={expanded} aria-controls={boxId}
            onClick={() => setExpanded(!expanded)}>{expanded ? 'Collapse' : 'Expand'}</button>
        </div>
      </div>
      <ErrorNote error={error} />
      <div class={`code log logbox ${expanded ? 'mon-log-tall' : 'mon-log-short'}`} id={boxId} ref={box} tabIndex={0}
        aria-label="Log text"
        onScroll={(e) => {
          const el = e.currentTarget as HTMLDivElement;
          stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
        }}>
        <pre>{text || (loading ? '' : q ? 'No lines match.' : 'Nothing in the log yet.')}</pre>
        {frame ? <pre class="frame">{frame}</pre> : null}
      </div>
      <p class="src mon-logpath">{path ? <code>{path}</code> : 'no log file yet'}{q ? ' · filtered' : ''}</p>
      {/* Only with Show commands on: the same read from a terminal, and the run's status. */}
      <Cli cmd={path ? (q ? `grep -E ${shq(q)} ${shq(path)}` : `tail -c ${TAIL} ${shq(path)}`) : null} />
      <Cli cmd={run.cli} />
    </div>
  );
}
