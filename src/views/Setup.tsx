// Setup (DESIGN §5.6): where the experiment's config, check and preprocessing stand, then the config editor. The
// stages come from the studio (files and runs); the GUI stores none of it.

import { useEffect, useState } from 'preact/hooks';
import type { RunSnapshot } from '../api/types.gen';
import { ErrorNote, Spinner } from '../components/ui';
import type { Experiment } from '../lib/experiments';
import { openLaunch } from '../state/launch';
import { selectedRun } from '../state/store';
import type { Config as ConfigView } from './Config';

/** The config editor brings a YAML parser, so it loads when first opened, not with the Monitor. */
function LazyConfig(props: { x: Experiment; run: RunSnapshot }) {
  const [View, setView] = useState<typeof ConfigView | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    import('./Config').then((m) => setView(() => m.Config), setError);
  }, []);
  if (error) return <ErrorNote error={error} />;
  return View ? <View {...props} /> : <p class="row muted"><Spinner /> Loading the editor…</p>;
}

const DONE_WORD: Record<string, string> = { configure: 'Config', check: 'Checked', preprocess: 'Preprocessed' };
const TODO_WORD: Record<string, string> = { configure: 'No config', check: 'Not checked', preprocess: 'Needs preprocessing' };

export function Setup({ x }: { x: Experiment }) {
  const stages = x.stages.filter((s) => s.key === 'configure' || s.key === 'check' || s.key === 'preprocess');
  const pre = stages.find((s) => s.key === 'preprocess');
  const needsPre = pre && pre.status !== 'done' && pre.status !== 'active' && pre.status !== 'wait';
  return (
    <>
      {stages.length ? (
        <div class="setup-strip">
          {stages.map((s) => (
            <span key={s.key} class={`setup-st ${s.status}`} title={s.why}>
              <span class="ic" aria-hidden="true">{s.status === 'done' ? '✓' : s.status === 'fail' ? '!' : ''}</span>
              {s.status === 'done' ? DONE_WORD[s.key] : s.status === 'active' || s.status === 'wait'
                ? `${s.label}: running` : TODO_WORD[s.key]}
            </span>
          ))}
          {needsPre ? (
            <button type="button" class="btn small primary"
              onClick={() => openLaunch({ key: x.key, kind: 'preprocess' })}>Preprocess…</button>
          ) : null}
        </div>
      ) : null}
      <LazyConfig x={x} run={selectedRun(x)} />
    </>
  );
}
