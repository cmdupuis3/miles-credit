// Hash routes, so the studio serves one page at `/` and links like `/#approvals` (the studio's approve_url) work.
//
//   #/                       the default: the first experiment, or the empty state
//   #/all                    all experiments
//   #/x/<save_loc>/<tab>     one experiment (tab: setup | training | testing | inference | files; the old
//                            monitor | config | launch | results still open the matching tab)
//   #approvals, #/approvals  the approvals view
//   #/new                    new experiment
//   #/activity               what the person and Claude did (DESIGN §5.10)

import { signal } from '@preact/signals';
import { tabNamed, type Tab } from './experiments';

export type Route =
  | { view: 'home' }
  | { view: 'all' }
  | { view: 'approvals' }
  | { view: 'new' }
  | { view: 'activity' }
  | { view: 'exp'; key: string; tab: Tab };

export function parseHash(hash: string): Route {
  const h = hash.replace(/^#/, '');
  if (h === 'approvals' || h === '/approvals') return { view: 'approvals' };
  if (h === '/all') return { view: 'all' };
  if (h === '/new') return { view: 'new' };
  if (h === '/activity') return { view: 'activity' };
  const m = /^\/x\/([^/]+)(?:\/([a-z]+))?\/?$/.exec(h);
  if (m) {
    let key: string;
    try {
      key = decodeURIComponent(m[1]!);
    } catch {
      return { view: 'home' };
    }
    const tab = tabNamed(m[2]) ?? 'training';
    return { view: 'exp', key, tab };
  }
  return { view: 'home' };
}

export function href(r: Route): string {
  switch (r.view) {
    case 'home':
      return '#/';
    case 'all':
      return '#/all';
    case 'approvals':
      return '#approvals';
    case 'new':
      return '#/new';
    case 'activity':
      return '#/activity';
    case 'exp':
      return `#/x/${encodeURIComponent(r.key)}/${r.tab}`;
  }
}

export const route = signal<Route>(parseHash(typeof location === 'undefined' ? '' : location.hash));

export function startRouter(): void {
  window.addEventListener('hashchange', () => {
    route.value = parseHash(location.hash);
  });
}

export function navigate(r: Route): void {
  const h = href(r);
  if (location.hash !== h) location.hash = h;
  else route.value = r;
}
