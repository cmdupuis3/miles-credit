// Empty, loading and error states (DESIGN §5.13).

import { useEffect, useState } from 'preact/hooks';
import { ConnectDialog } from '../components/ConnectDialog';
import { Cli, ErrorNote } from '../components/ui';
import { api, type ApiError } from '../api/client';
import { href } from '../lib/router';
import { hosts, hostsLoaded } from '../state/store';

export function LoggedOut() {
  const [hostNames, setHostNames] = useState<string[] | null>(null);
  const [login, setLogin] = useState<string | null>(null);
  useEffect(() => {
    api.session().then((s) => setHostNames(s.hosts), () => setHostNames([]));
  }, []);
  return (
    <div class="full">
      <div class="panel">
        <div class="brand"><span class="globe" aria-hidden="true" /> CREDIT Studio</div>
        <h1>Log in</h1>
        {hostNames?.length ? (
          <>
            <p>Log in with your HPC login: the password and Duo you use for it. That also connects the studio to the
              host.</p>
            <div class="row">
              {hostNames.map((h) => (
                <button type="button" class="btn primary" key={h} onClick={() => setLogin(h)}>Log in with {h}</button>
              ))}
            </div>
            <p class="small muted">Or open the one-time link <code>credit-studio</code> printed in its terminal (press
              Enter there for a new one). Use the link the first time you connect to a host, to check its host key.</p>
          </>
        ) : (
          <p>Open the one-time link <code>credit-studio</code> printed in its terminal, or press Enter there for a new
            one. A link works once, for 10 minutes.</p>
        )}
        <p class="small muted">This happens after the studio restarts (sessions live only in its memory) or after 7
          days. Your runs keep going on HPC either way.</p>
        <div><button type="button" class="btn" onClick={() => location.reload()}>Reload</button></div>
      </div>
      {login ? <ConnectDialog host={login} studio onClose={() => setLogin(null)} /> : null}
    </div>
  );
}

export function StudioDown({ message }: { message: string }) {
  return (
    <div class="banner err" role="alert">
      <div class="bx">
        <span class="lead">CREDIT Studio isn't answering.</span>
        <span class="detail">{message} What's on screen is from before it stopped.</span>
      </div>
    </div>
  );
}

export function EmptyRuns({ error }: { error: ApiError | null }) {
  const [connect, setConnect] = useState<string | null>(null);
  const hs = hosts.value;
  const needs = hs.filter((h) => h.state === 'needs_login');
  const unconfigured = hs.filter((h) => h.hello?.policy?.configured === false);
  return (
    <section class="work">
      <h1>No experiments yet</h1>
      {error ? <ErrorNote error={error} /> : null}
      {hostsLoaded.value && !hs.length ? (
        <div class="empty">
          <b>No hosts configured.</b>
          <span>Add one on this machine, then restart the studio:</span>
          <Cli always cmd="credit-mcp add-host casper --ssh USER@casper.hpc.ucar.edu --python /path/to/env/bin/python" />
        </div>
      ) : null}
      {needs.map((h) => (
        <div class="empty" key={h.host}>
          <b>{h.host} needs a login.</b>
          <span>Runs on {h.host} show up once the studio can reach it.</span>
          {h.transport === 'inproc' ? (
            <button type="button" class="btn primary" onClick={() => setConnect(h.host)}>Connect to {h.host}</button>
          ) : h.login_command ? <Cli always cmd={h.login_command} /> : null}
        </div>
      ))}
      {unconfigured.map((h) => (
        <div class="empty" key={`cfg-${h.host}`}>
          <b>No folders set up on {h.host}.</b>
          <span>Choose which folders the studio may use, on {h.host}:</span>
          <Cli always cmd={h.hello?.policy?.setup_command ?? 'credit remote-setup'} />
        </div>
      ))}
      <div class="empty">
        <b>Start one</b>
        <span>Create a config and launch it, or adopt a run that was started outside credit-mcp (Claude can do that
          with <code>adopt_run</code>; it asks you here first).</span>
        <div class="row">
          <a class="btn primary" href={href({ view: 'new' })}>New experiment</a>
          <Cli always cmd="credit submit -c config.yml" />
        </div>
      </div>
      {connect ? <ConnectDialog host={connect} onClose={() => setConnect(null)} /> : null}
    </section>
  );
}
