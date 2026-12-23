// The shell (DESIGN §5): top bar, experiment rail, workspace. One column on a phone.

import { useEffect } from 'preact/hooks';
import { Rail } from './components/Rail';
import { GuideHalo } from './components/GuideHalo';
import { ShowBanners } from './components/ShowBanner';
import { TopBar } from './components/TopBar';
import { Toast } from './components/ui';
import { defaultTab } from './lib/experiments';
import { navigate, route } from './lib/router';
import { experiments, loggedOut, runsError, runsLoaded, studioDown } from './state/store';
import { Activity } from './views/Activity';
import { AllExperiments } from './views/AllExperiments';
import { Approvals } from './views/Approvals';
import { EmptyRuns, LoggedOut, StudioDown } from './views/Empty';
import { Experiment } from './views/Experiment';
import { NewExperiment } from './views/NewExperiment';

function Workspace() {
  const r = route.value;
  const list = experiments.value;

  // "#/" opens the experiment that most needs attention (the rail's first).
  useEffect(() => {
    if (r.view === 'home' && list[0]) navigate({ view: 'exp', key: list[0].key, tab: defaultTab(list[0]) });
  }, [r.view, list[0]?.key]);

  if (r.view === 'approvals') return <Approvals />;
  if (r.view === 'activity') return <Activity />;
  if (r.view === 'all') return <AllExperiments />;
  if (r.view === 'new') return <NewExperiment />;
  if (!runsLoaded.value) return <section class="work"><p class="muted">Loading experiments…</p></section>;
  if (r.view === 'exp') {
    const x = list.find((e) => e.key === r.key);
    if (x) return <Experiment x={x} tab={r.tab} />;
    return (
      <section class="work">
        <div class="empty">
          <b>No experiment at <code>{r.key}</code>.</b>
          <span>It may have been removed from the ledger, or it's on a host that isn't connected.</span>
          <a class="btn" href="#/all">All experiments</a>
        </div>
      </section>
    );
  }
  if (!list.length) return <EmptyRuns error={runsError.value} />;
  return <section class="work"><p class="muted">Opening…</p></section>;
}

export function App() {
  if (loggedOut.value) return <LoggedOut />;
  return (
    <>
      <a class="skip" href="#main">Skip to content</a>
      <TopBar />
      <div class="shell gutter">
        <Rail />
        <main id="main" class="col" style={{ gap: '16px', minWidth: 0 }}>
          {studioDown.value ? <StudioDown message={studioDown.value} /> : null}
          <ShowBanners />
          <Workspace />
        </main>
      </div>
      <GuideHalo />
      <Toast />
    </>
  );
}
