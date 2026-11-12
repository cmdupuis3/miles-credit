// The Connect dialog (DESIGN §5.1, CONTRACTS "Logging in to an inproc host"): the host-key fingerprint on first
// contact, then the password and Duo prompts relayed one by one. Nothing is stored: answers are read from the form,
// sent, and the inputs cleared.
//
// `studio`: the same prompts log this browser in to CREDIT Studio (CONTRACTS "Logging in to CREDIT Studio"), from the
// logged-out page. The studio sets the session cookie on the last step; the page then reloads with it.

import type { JSX, TargetedEvent } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { api, errorText } from '../api/client';
import { loadHosts, syncNow } from '../state/store';
import { Dialog, Spinner } from './ui';
import type { LoginStep } from '../api/types.gen';

type Phase =
  | { kind: 'starting' }
  | { kind: 'step'; step: LoginStep }
  | { kind: 'waiting' }
  | { kind: 'failed'; message: string };

export function ConnectDialog({ host, onClose, studio = false }: { host: string; onClose: () => void;
  studio?: boolean }) {
  const [phase, setPhase] = useState<Phase>({ kind: 'starting' });
  const form = useRef<HTMLFormElement>(null);
  const begin = () => (studio ? api.sessionLogin(host) : api.login(host));

  const show = (step: LoginStep) => {
    if (step.state === 'connected') {
      if (studio) {
        location.reload();
        return;
      }
      onClose();
      void loadHosts();
      void syncNow();
      return;
    }
    if (step.state === 'failed') {
      setPhase({ kind: 'failed', message: step.error || 'The login failed.' });
      return;
    }
    setPhase({ kind: 'step', step });
  };

  useEffect(() => {
    let live = true;
    begin().then((s) => live && show(s), (e) => live && setPhase({ kind: 'failed', message: errorText(e) }));
    return () => {
      live = false;
    };
  }, [host]);

  useEffect(() => {
    form.current?.querySelector<HTMLInputElement>('input')?.focus();
  }, [phase]);

  const submit = async (e: TargetedEvent<HTMLFormElement, Event>) => {
    e.preventDefault();
    if (phase.kind !== 'step' || !phase.step.login_id) return;
    const step = phase.step;
    let body: { responses?: string[]; trust_host_key?: boolean };
    if (step.state === 'confirm_host_key') {
      body = { trust_host_key: true };
    } else {
      const inputs = Array.from(form.current?.querySelectorAll<HTMLInputElement>('input[data-resp]') ?? []);
      body = { responses: inputs.map((i) => i.value) };
      for (const i of inputs) i.value = ''; // don't keep credentials in the page
    }
    setPhase({ kind: 'waiting' });
    try {
      show(await (studio ? api.sessionLoginContinue(host, step.login_id!, body)
        : api.loginContinue(host, step.login_id!, body)));
    } catch (err) {
      setPhase({ kind: 'failed', message: errorText(err) });
    }
    body = {};
  };

  let content: JSX.Element;
  let primary: string | null = 'Continue';
  if (phase.kind === 'starting') {
    content = <p class="row muted"><Spinner /> Connecting to {host}…</p>;
    primary = null;
  } else if (phase.kind === 'waiting') {
    content = <p class="row muted"><Spinner /> Waiting for {host}. Approve the Duo request if one was sent.</p>;
    primary = null;
  } else if (phase.kind === 'failed') {
    content = (
      <div class="col">
        <p>{host} didn't let us in. Its message:</p>
        <pre class="tb">{phase.message}</pre>
        <p class="small muted">Nothing was stored. If every login node refused before asking for a password, the
          center may be in maintenance.</p>
      </div>
    );
    primary = null;
  } else if (phase.step.state === 'confirm_host_key') {
    const k = phase.step.host_key;
    content = (
      <div class="col">
        <p>First connection to <b>{host}</b>. Check that this host key fingerprint matches the one your HPC center
          publishes before you trust it:</p>
        <div class="fingerprint">{k?.type}<br />{k?.fingerprint}</div>
      </div>
    );
    primary = 'Trust and continue';
  } else {
    const step = phase.step;
    content = (
      <div class="col">
        {step.instructions ? <pre class="tb">{step.instructions}</pre> : null}
        {(step.prompts ?? []).map((p, i) => (
          <div class="col" key={`${step.login_id}-${i}`}>
            <label for={`resp-${i}`}>{p.prompt}</label>
            {p.echo ? (
              <input id={`resp-${i}`} data-resp="" type="text" spellcheck={false} autocomplete="off"
                autoCapitalize="off" />
            ) : (
              <input id={`resp-${i}`} data-resp="" type="password" autocomplete="one-time-code" />
            )}
          </div>
        ))}
        <p class="small muted">Sent to {host} and forgotten: the studio holds only the open session, in memory.
          {studio ? ' Logging in to ' + host + ' also logs this browser in to CREDIT Studio.' : ''}</p>
      </div>
    );
  }

  return (
    <Dialog title={studio ? `Log in with ${host}` : `Connect to ${host}`} onClose={onClose}
      footer={
        <>
          <button type="button" class="btn" onClick={onClose}>{phase.kind === 'failed' ? 'Close' : 'Cancel'}</button>
          {phase.kind === 'failed' ? (
            <button type="button" class="btn primary" onClick={() => {
              setPhase({ kind: 'starting' });
              begin().then(show, (e) => setPhase({ kind: 'failed', message: errorText(e) }));
            }}>Try again</button>
          ) : primary ? (
            <button type="submit" form="connect-form" class="btn primary">{primary}</button>
          ) : null}
        </>
      }>
      <form id="connect-form" ref={form} autocomplete="off" onSubmit={submit}>{content}</form>
    </Dialog>
  );
}
