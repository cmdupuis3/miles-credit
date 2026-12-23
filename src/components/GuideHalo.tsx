// Claude's guide on screen (DESIGN §5.10): a gently pulsing halo around the element the top step points at, and a
// small bar with Claude's note, Skip and Stop. The halo never takes clicks; clicking the element itself pops the step
// (state/guide.ts). When the element isn't on this page, the bar says where it is and offers to go there.

import { useEffect, useRef, useState } from 'preact/hooks';
import { placement, stepName } from '../lib/guide';
import { navigate, route } from '../lib/router';
import { guide, popGuide, stopGuide, topElement } from '../state/guide';
import { experiments } from '../state/store';
import { railOpen } from './TopBar';
import { toast } from './ui';

interface Box { top: number; left: number; width: number; height: number }

const PAD = 6;

function reducedMotion(): boolean {
  return typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
}

export function GuideHalo() {
  const g = guide.value;
  const s = g.steps[0];
  const [box, setBox] = useState<Box | null>(null);
  const scrolledFor = useRef<string | null>(null);
  const hadSteps = useRef(false);

  // Follow the element: at once on scroll and resize, and a few times a second for re-renders and layout shifts.
  useEffect(() => {
    if (!s) {
      setBox(null);
      return;
    }
    let prev = '';
    const tick = () => {
      const el = topElement();
      const r = el?.getBoundingClientRect() ?? null;
      const key = r ? `${Math.round(r.top)},${Math.round(r.left)},${Math.round(r.width)},${Math.round(r.height)}` : '';
      if (key !== prev) {
        prev = key;
        setBox(r ? { top: r.top - PAD, left: r.left - PAD, width: r.width + 2 * PAD, height: r.height + 2 * PAD } : null);
      }
      if (el && r && scrolledFor.current !== s.id) {
        scrolledFor.current = s.id;
        if (r.top < 64 || r.bottom > innerHeight - 140) {
          el.scrollIntoView({ block: 'center', behavior: reducedMotion() ? 'auto' : 'smooth' });
        }
      }
    };
    tick();
    const timer = setInterval(tick, 200);
    window.addEventListener('scroll', tick, { capture: true, passive: true });
    window.addEventListener('resize', tick);
    return () => {
      clearInterval(timer);
      window.removeEventListener('scroll', tick, { capture: true });
      window.removeEventListener('resize', tick);
    };
  }, [s?.id]);

  useEffect(() => {
    if (g.steps.length) hadSteps.current = true;
    else if (hadSteps.current && g.done && !g.stopped) {
      hadSteps.current = false;
      toast("That's the end of Claude's guide.");
    }
  }, [g.steps.length]);

  if (!s) return null;
  const total = g.done + g.steps.length;
  const where = placement(s, route.value, experiments.value);
  const inRail = s.target === 'experiment' || s.target === 'nav:new' || s.target === 'nav:all';
  let status;
  if (box) status = <span class="small muted">Click the highlighted part to go on.</span>;
  else if (!where.here) {
    status = (
      <span class="row small muted">It's on {where.where}.
        {where.go ? <button type="button" class="btn small" onClick={() => navigate(where.go!)}>Take me there</button>
          : null}
      </span>
    );
  } else if (inRail && !railOpen.value) {
    status = (
      <span class="row small muted">It's in the experiments menu.
        <button type="button" class="btn small" onClick={() => { railOpen.value = true; }}>Open it</button>
      </span>
    );
  } else if (s.target === 'panel:plan' || s.target === 'button:submit') {
    status = <span class="small muted">It's in the launch dialog: open it with Launch… at the top of the experiment.</span>;
  } else {
    status = <span class="small muted">It isn't showing on this page{s.target.startsWith('field:') ?
      ' (is its section open as YAML?)' : ''}. Skip it, or ask Claude.</span>;
  }

  return (
    <>
      {box ? <div class="guide-halo" aria-hidden="true"
        style={{ top: `${box.top}px`, left: `${box.left}px`, width: `${box.width}px`, height: `${box.height}px` }} />
        : null}
      <aside class="guide-bar" aria-live="polite" aria-label="Claude's guide">
        <div class="row">
          <span class="who agent">Claude</span>
          <b class="grow">Step {g.done + 1} of {total}: {stepName(s, experiments.value)}</b>
        </div>
        {s.note ? <div class="guide-note">{s.note}</div> : null}
        {status}
        <div class="acts row">
          <button type="button" class="btn small" onClick={() => popGuide(s, 'skipped')}>Skip</button>
          <button type="button" class="btn small ghost" onClick={stopGuide}>Stop guide</button>
        </div>
      </aside>
    </>
  );
}
