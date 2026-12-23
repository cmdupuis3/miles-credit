// New experiment (DESIGN §5.12), first cut: start from a template shipped with CREDIT (`credit init`), or use the
// guided setup and converter from the CLI. The full six-step wizard needs the dataset presets as data (gap 7) and a
// remote `convert` (gap 6).

import { useEffect, useState } from 'preact/hooks';
import { api } from '../api/client';
import type { EditResult } from '../api/types.gen';
import { Cli, ErrorNote, Spinner, toast } from '../components/ui';
import { shq } from '../lib/format';
import { hosts, loadRuns } from '../state/store';

export function NewExperiment() {
  const connected = hosts.value.filter((h) => h.state === 'connected' || h.state === 'local');
  const [host, setHost] = useState<string>(connected[0]?.host ?? hosts.value[0]?.host ?? '');
  const [examples, setExamples] = useState<string[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [name, setName] = useState<string | null>(null);
  const [dest, setDest] = useState('');
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<EditResult | null>(null);
  const root = hosts.value.find((h) => h.host === host)?.hello?.allowed_roots?.[0] ?? '';

  useEffect(() => {
    if (!host) return;
    setExamples(null);
    setError(null);
    api.examples(host).then(setExamples, setError);
  }, [host]);

  useEffect(() => {
    if (name && !dest) setDest(`${root ? `${root.replace(/\/+$/, '')}/` : ''}configs/${name.replace(/\.ya?ml$/, '')}.yml`);
  }, [name]);

  return (
    <section class="work" aria-labelledby="new-h">
      <h1 id="new-h">New experiment</h1>
      <div class="big-choice">
        <div class="choice" aria-pressed="true">
          <b>From a template</b>
          <span>Copy an example config shipped with CREDIT, then edit it.</span>
          <code class="faint">credit init</code>
        </div>
        <div class="choice">
          <b>Guided setup</b>
          <span>Answer questions about data, variables, dates and compute; it writes the config.</span>
          <Cli always cmd="credit begin" />
        </div>
        <div class="choice">
          <b>Convert a gen1 config</b>
          <span>Turn an older config into a gen2 one.</span>
          <Cli always cmd="credit convert -c old.yml -o new.yml" />
        </div>
      </div>
      <div class="panel col">
        <div class="panel-h" style={{ marginBottom: 0 }}>
          <h2>Templates</h2>
          {hosts.value.length > 1 ? (
            <select class="btn small" value={host} aria-label="Host"
              onChange={(e) => setHost((e.currentTarget as HTMLSelectElement).value)}>
              {hosts.value.map((h) => <option key={h.host} value={h.host}>{h.host} · {h.state.replace('_', ' ')}</option>)}
            </select>
          ) : null}
        </div>
        <ErrorNote error={error} />
        {!examples && !error ? <p class="row muted"><Spinner /> Asking {host} for its examples…</p> : null}
        {examples ? (
          <div class="cards">
            {examples.map((e) => (
              <button type="button" class="choice" key={e} aria-pressed={name === e}
                onClick={() => { setName(e); setDest(''); setConfirm(false); setDone(null); }}>
                <b>{e}</b><span>config/gen_2/examples</span>
              </button>
            ))}
            {!examples.length ? <span class="muted">No examples on {host}.</span> : null}
          </div>
        ) : null}
        {name ? (
          <div class="col">
            <div class="field wide">
              <label for="dest">Copy to <span class="k">a new file inside your folders on {host}</span></label>
              <input id="dest" type="text" value={dest} spellcheck={false}
                onInput={(e) => { setDest((e.currentTarget as HTMLInputElement).value); setConfirm(false); }} />
            </div>
            {!confirm ? (
              <div><button type="button" class="btn primary" disabled={!dest.trim()} onClick={() => setConfirm(true)}>
                Copy…</button></div>
            ) : (
              <div class="confirm">
                <b>Write a new file <code>{dest}</code> on {host}?</b>
                <span class="small">It must not exist yet; nothing is overwritten. The copy is checked afterwards.</span>
                <div class="row">
                  <button type="button" class="btn primary" disabled={busy} onClick={async () => {
                    setBusy(true);
                    setError(null);
                    try {
                      setDone(await api.copyTemplate({ name, dest: dest.trim(), check: true, host }));
                      toast(`Wrote ${dest.trim()}`);
                      void loadRuns();
                    } catch (e) {
                      setError(e);
                    }
                    setBusy(false);
                    setConfirm(false);
                  }}>{busy ? 'Copying…' : 'Write it'}</button>
                  <button type="button" class="btn" onClick={() => setConfirm(false)}>Back</button>
                </div>
              </div>
            )}
            <Cli cmd={`credit init --example ${shq(name)} -o ${shq(dest || 'config.yml')}`} />
          </div>
        ) : null}
        {done ? (
          <div class="fmsg i">
            <span class="t">Wrote <code>{done.path}</code>{done.check ? ` · check: ${done.check.errors} errors, ` +
              `${done.check.warnings} warnings` : ''}.</span>
            <span>It shows up as an experiment once a run is submitted from it. Plan one with:</span>
            <Cli cmd={`credit submit -c ${shq(done.path)}`} />
          </div>
        ) : null}
      </div>
    </section>
  );
}
