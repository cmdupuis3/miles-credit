// The top bar (DESIGN §5.1): brand, a chip per host with its connection state, sync status, approvals.

import { signal } from '@preact/signals';
import { useState } from 'preact/hooks';
import { api, errorText } from '../api/client';
import { ago, clockTime, duration, parseTime } from '../lib/format';
import { href } from '../lib/router';
import {
  hosts, lastSync, loadHosts, now, pendingApprovals, runs, streamStatus, syncError, syncing, syncNow, type HostView,
} from '../state/store';
import { showCommands } from '../state/prefs';
import { ConnectDialog } from './ConnectDialog';
import { Cli, Dialog, Spinner, toast } from './ui';

export const railOpen = signal(false);

/** The newest `as_of` among a host's runs: its last good sync. */
function lastGood(host: string): number | null {
  let best: number | null = null;
  for (const r of runs.value) {
    if (r.host !== host) continue;
    const t = parseTime(r.as_of);
    if (t !== null && (best === null || t > best)) best = t;
  }
  return best;
}

function chipText(h: HostView): { cls: string; dot: string; state: string; detail: string } {
  switch (h.state) {
    case 'connected':
    case 'local':
      // Connected is the normal state: the dot says it; the session's age is in the host dialog.
      return { cls: '', dot: '', state: h.state === 'local' ? 'local' : 'connected', detail: '' };
    case 'needs_login':
      return { cls: 'needs', dot: 'warn', state: 'needs login', detail: '' };
    case 'unreachable': {
      const t = lastGood(h.host);
      return { cls: 'down', dot: 'err', state: 'unreachable',
        detail: t ? ` · last sync ${clockTime(t, false)}` : '' };
    }
    default:
      return { cls: '', dot: 'off', state: String(h.state), detail: '' };
  }
}

function HostChip({ h, onConnect, onOpen }: { h: HostView; onConnect: () => void; onOpen: () => void }) {
  const t = chipText(h);
  const canConnect = h.transport === 'inproc' && h.state === 'needs_login';
  return (
    <span class={`host ${t.cls}`}>
      <span class={`dot ${t.dot}`} aria-hidden="true" />
      <button type="button" class="host-name" onClick={onOpen}
        title={h.detail ?? undefined} aria-label={`${h.host}: ${t.state}. Details`}>
        <b>{h.host}</b>
      </button>
      {h.state === 'connected' || h.state === 'local' ? <span class="sr-only">{t.state}</span>
        : <span class="host-detail">{t.state}{t.detail}</span>}
      {canConnect ? <button type="button" class="btn small primary" data-guide={`button:connect:${h.host}`}
        onClick={onConnect}>Connect</button> : null}
    </span>
  );
}

function HostDialog({ h, onClose, onConnect }: { h: HostView; onClose: () => void; onConnect: () => void }) {
  const [busy, setBusy] = useState(false);
  const hello = h.hello;
  const pol = hello?.policy;
  const t = lastGood(h.host);
  return (
    <Dialog title={h.host} onClose={onClose}
      footer={
        <>
          {h.transport === 'inproc' && (h.state === 'connected') ? (
            <button type="button" class="btn" disabled={busy} onClick={async () => {
              setBusy(true);
              try {
                await api.logout(h.host);
                toast(`Disconnected from ${h.host}`);
              } catch (e) {
                toast(errorText(e), true);
              }
              setBusy(false);
              void loadHosts();
              onClose();
            }}>Disconnect</button>
          ) : null}
          {h.transport === 'inproc' && h.state !== 'connected' ? (
            <button type="button" class="btn primary" onClick={onConnect}>Connect</button>
          ) : null}
          <button type="button" class="btn" onClick={onClose}>Close</button>
        </>
      }>
      <dl class="kv">
        <dt>State</dt><dd>{h.state.replace('_', ' ')}{h.detail ? ` · ${h.detail}` : ''}</dd>
        <dt>Session</dt>
        <dd>{h.transport === 'inproc' ? 'held in memory by this studio' :
          h.transport === 'ssh' ? 'OpenSSH ControlMaster' : h.transport ?? '—'}
          {typeof h.master_age_s === 'number' ? ` · up ${duration(h.master_age_s)}` : ''}</dd>
        <dt>Last good sync</dt><dd>{t ? `${clockTime(t)} (${ago(t, now.value)})` : '—'}</dd>
        {hello ? (
          <>
            <dt>CREDIT</dt><dd>{hello.credit_version ?? '?'} · Python {hello.python ?? '?'}</dd>
            <dt>As</dt><dd>{hello.user ?? '?'}@{hello.host ?? '?'} ({hello.system ?? '?'})</dd>
            <dt>Folders</dt>
            <dd>{hello.allowed_roots?.length ? hello.allowed_roots.map((r) => <div key={r}><code>{r}</code></div>)
              : 'none set up'}</dd>
            {pol?.budgets ? (
              <>
                <dt>Budgets</dt>
                <dd>{pol.budgets.max_gpu_hours_per_plan ?? '∞'} GPU-h per plan ·{' '}
                  {pol.budgets.max_gpu_hours_per_day ?? '∞'} per day
                  {typeof pol.used_gpu_hours_24h === 'number' ? ` · ${pol.used_gpu_hours_24h} used in 24 h` : ''}</dd>
              </>
            ) : null}
          </>
        ) : null}
      </dl>
      {h.state === 'needs_login' && h.login_command ? (
        <div class="col">
          <p class="small">Log in from a terminal, then sync:</p>
          <Cli always cmd={h.login_command} />
        </div>
      ) : null}
      {pol && pol.configured === false ? (
        <p class="fmsg w">No folders are set up on {h.host} yet. Run <code>{pol.setup_command ?? 'credit remote-setup'}</code> there
          to choose which folders the studio may read and write.</p>
      ) : null}
    </Dialog>
  );
}

export function TopBar() {
  const [connect, setConnect] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const hs = hosts.value;
  const n = pendingApprovals.value.length;
  const offline = hs.length > 0 && hs.every((h) => h.state === 'unreachable' || h.state === 'needs_login');
  const sync = lastSync.value;
  const openHost = hs.find((h) => h.host === open);

  let syncText: string;
  if (syncing.value) syncText = 'syncing…';
  else if (offline) syncText = sync ? `offline since ${clockTime(sync, false)}` : 'offline';
  else syncText = sync ? `synced ${ago(sync, now.value)}` : 'not synced yet';

  return (
    <header class="topbar gutter">
      <button type="button" class="btn small rail-toggle" aria-expanded={railOpen.value}
        onClick={() => { railOpen.value = !railOpen.value; }}>Experiments</button>
      <a class="brand" href={href({ view: 'home' })}>
        <span class="globe" aria-hidden="true" />
        CREDIT Studio
      </a>
      {hs.map((h) => (
        <HostChip key={h.host} h={h} onConnect={() => setConnect(h.host)} onOpen={() => setOpen(h.host)} />
      ))}
      {!hs.length ? <span class="host"><span class="dot off" />no hosts</span> : null}
      <span class="spacer" />
      {streamStatus.value !== 'open' ? (
        <span class="small muted row" title="The live connection to the studio is being re-established">
          <span class="live-dot off" /> reconnecting
        </span>
      ) : null}
      <button type="button" class={`syncbtn${offline ? ' offline' : ''}`} data-guide="button:sync"
        onClick={() => void syncNow()}
        title={syncError.value ?? 'Sync now'}>
        {syncing.value ? <Spinner label="Syncing" /> : null}
        {syncText}
        {syncError.value ? ' · sync failed' : ''}
      </button>
      <button type="button" class="btn small ghost cmd-toggle" aria-pressed={showCommands.value}
        title="Show the equivalent credit command beside every action"
        onClick={() => { showCommands.value = !showCommands.value; }}>
        {showCommands.value ? 'Hide commands' : 'Show commands'}</button>
      <a class="btn small ghost" data-guide="nav:activity" href={href({ view: 'activity' })}
        title="What you and Claude did in the studio">Activity</a>
      <a class={`btn small appr-btn${n ? ' has' : ''}`} data-guide="nav:approvals"
        href={href({ view: 'approvals' })}>
        Approvals{n ? <span class="badge err" aria-label={`${n} waiting`}>{n}</span> : null}
      </a>
      {connect ? <ConnectDialog host={connect} onClose={() => setConnect(null)} /> : null}
      {openHost ? (
        <HostDialog h={openHost} onClose={() => setOpen(null)}
          onConnect={() => { setOpen(null); setConnect(openHost.host); }} />
      ) : null}
    </header>
  );
}
