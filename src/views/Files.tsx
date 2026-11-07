// Files (DESIGN §5.9): the save_loc listing, explained. Everything is inside the host's allowed folders; paths outside
// them aren't listed (forbidden_path). Text files open in a viewer; binaries over 64 KB aren't fetched.

import { useEffect, useState } from 'preact/hooks';
import { api, ApiError } from '../api/client';
import type { RemoteFile } from '../api/extra';
import type { Listing, Outputs, RunSnapshot } from '../api/types.gen';
import { Cli, Dialog, ErrorNote, Spinner } from '../components/ui';
import type { Experiment } from '../lib/experiments';
import { bytes, dateTime, relTo, shq } from '../lib/format';

const TEXT = /\.(ya?ml|csv|json|jsonl|txt|log|md|sh|py|cfg|ini|out|err|o\d+)$|^\d+\.log$/i;
const VIEW_LIMIT = 64 * 1024;

function explain(name: string, isDir: boolean, run: RunSnapshot): { what: string; kind?: string } | null {
  if (isDir) {
    if (name === 'logs') return { what: 'scheduler logs, one per job' };
    if (name === 'tensorboard') return { what: 'TensorBoard event logs' };
    if (name === '.credit') return { what: 'run records: run.json, events, job scripts' };
    if (name === 'runs') return { what: 'one folder per run' };
    if (name === 'forecasts' || name === 'rollout') return { what: 'rollout forecasts' };
    if (name === 'events') return { what: 'event logs written by the jobs and the trainer' };
    if (name === 'scripts') return { what: 'the exact batch scripts that were submitted' };
    return null;
  }
  if (name.endsWith('.pt') || name.endsWith('.pth')) {
    const kind = /best/i.test(name) ? 'best' : /ema/i.test(name) ? 'ema' : /backup|bak/i.test(name) ? 'backup' : 'latest';
    const lc = run.last_checkpoint;
    const epoch = lc && lc.path.endsWith(`/${name}`) && lc.epoch !== null ? ` · after epoch ${lc.epoch + 1}` : '';
    return { what: `checkpoint${epoch}`, kind };
  }
  if (name === 'training_log.csv') return { what: 'one row per epoch: losses and metrics' };
  if (name === 'model.yml') return { what: 'the config the trainer saved' };
  if (name === 'config_reload.yml') return { what: 'the config for resuming' };
  if (name === 'channel_schema.yaml') return { what: 'the variable and channel layout' };
  if (name === 'config.yml') return { what: 'this run’s config' };
  if (name === 'run.json') return { what: 'the run record' };
  if (name.endsWith('.nc')) return { what: 'NetCDF output' };
  return null;
}

function Viewer({ path, host, onClose }: { path: string; host: string; onClose: () => void }) {
  const [file, setFile] = useState<RemoteFile | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    api.file(path, { host, length: VIEW_LIMIT }).then(setFile, setError);
  }, [path]);
  return (
    <Dialog wide title={path.slice(path.lastIndexOf('/') + 1)} onClose={onClose}>
      <code class="small muted wrap-any">{path}</code>
      <ErrorNote error={error} />
      {!file && !error ? <p class="row muted"><Spinner /> Reading…</p> : null}
      {file && file.encoding !== 'utf-8' ? <p class="muted">Binary file ({bytes(file.size)}); not shown.</p> : null}
      {file && file.encoding === 'utf-8' ? (
        <>
          <div class="code" style={{ maxHeight: '60vh' }}><pre>{file.data}</pre></div>
          {!file.eof ? <p class="small muted">First {bytes(file.data.length)} of {bytes(file.size)}.</p> : null}
          <span class="src">text from HPC, shown as text · sha256 {file.sha256.slice(0, 12)}…</span>
        </>
      ) : null}
      <Cli cmd={`cat ${shq(path)}`} />
    </Dialog>
  );
}

export function Files({ x, run }: { x: Experiment; run: RunSnapshot }) {
  const root = x.saveLoc;
  const [dir, setDir] = useState(root ?? '');
  const [listing, setListing] = useState<Listing | null>(null);
  const [outputs, setOutputs] = useState<Outputs | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const [open, setOpen] = useState<string | null>(null);

  useEffect(() => {
    setDir(root ?? '');
  }, [root]);

  useEffect(() => {
    if (!dir) return;
    setLoading(true);
    setError(null);
    api.files(dir, undefined, run.host).then((l) => {
      setListing(l);
      setLoading(false);
    }, (e) => {
      setError(e);
      setListing(null);
      setLoading(false);
    });
  }, [dir, run.host]);

  useEffect(() => {
    api.outputs(run.run_id).then(setOutputs, () => setOutputs(null));
  }, [run.run_id]);

  if (!root) return <div class="empty">This run has no <code>save_loc</code> recorded.</div>;
  const rel = relTo(dir, root);
  const crumbs = dir === root ? [] : rel.split('/');
  const forbidden = error instanceof ApiError && error.code === 'forbidden_path';
  return (
    <>
      <div class="panel">
        <div class="panel-h">
          <div class="crumbs" aria-label="Folder">
            <button type="button" onClick={() => setDir(root)}>{root}</button>
            {crumbs.map((c, i) => (
              <span key={i}>/<button type="button" onClick={() => setDir(`${root}/${crumbs.slice(0, i + 1).join('/')}`)}>
                {c}</button></span>
            ))}
          </div>
          {loading ? <Spinner /> : null}
        </div>
        {forbidden ? (
          <div class="empty">
            <b>Outside the folders the studio may read on {run.host}.</b>
            <span>Add the folder there with:</span>
            <Cli cmd="credit remote-setup" />
          </div>
        ) : <ErrorNote error={error} />}
        {listing ? (
          <div class="files" role="list">
            {listing.entries.map((e) => {
              const full = `${dir}/${e.name}`;
              const info = explain(e.name, e.type === 'dir', run);
              const viewable = e.type === 'file' && (TEXT.test(e.name) || (e.size ?? 0) <= VIEW_LIMIT);
              return (
                <div role="listitem" key={e.name} style={{ display: 'contents' }}>
                  <span>
                    {e.type === 'dir' ? (
                      <button type="button" class="dir mono" onClick={() => setDir(full)}>{e.name}/</button>
                    ) : viewable ? (
                      <button type="button" class="f mono" onClick={() => setOpen(full)}>{e.name}</button>
                    ) : <code>{e.name}</code>}
                    {info?.kind ? <> <span class={`kind ${info.kind}`}>{info.kind}</span></> : null}
                    {info ? <span class="faint"> · {info.what}</span> : null}
                  </span>
                  <span class="faint num">{e.type === 'file' ? bytes(e.size) : ''}</span>
                  <span class="faint">{e.mtime ? dateTime(Number(e.mtime)) : ''}</span>
                </div>
              );
            })}
            {!listing.entries.length ? <span class="muted">Empty folder.</span> : null}
          </div>
        ) : null}
        {listing?.truncated ? <p class="small muted">The listing was cut short.</p> : null}
        <div style={{ marginTop: '10px' }}><Cli cmd={`ls -la ${shq(dir)}`} /></div>
      </div>
      {outputs ? (
        <div class="panel">
          <div class="panel-h"><h2>Outputs of this run</h2><span class="src"><code>{run.run_id}</code></span></div>
          <div class="files">
            {outputs.checkpoints.map((c) => {
              const name = c.path.slice(c.path.lastIndexOf('/') + 1);
              const info = explain(name, false, run);
              return (
                <div key={c.path} style={{ display: 'contents' }}>
                  <span><code>{relTo(c.path, root)}</code> {info?.kind ? <span class={`kind ${info.kind}`}>{info.kind}</span> :
                    null}<span class="faint"> · {info?.what ?? 'checkpoint'}</span></span>
                  <span class="faint num">{bytes(c.size)}</span>
                  <span class="faint">{c.mtime ? dateTime(Number(c.mtime)) : ''}</span>
                </div>
              );
            })}
            {outputs.files.map((f) => (
              <div key={f.path} style={{ display: 'contents' }}>
                <span><code>{relTo(f.path, root)}</code></span>
                <span class="faint num">{bytes(f.size)}</span>
                <span class="faint">{f.mtime ? dateTime(Number(f.mtime)) : ''}</span>
              </div>
            ))}
            {!outputs.checkpoints.length && !outputs.files.length ? <span class="muted">No outputs yet.</span> : null}
          </div>
          {outputs.forecast_dir ? <p class="small">Forecasts in <code>{outputs.forecast_dir}</code></p> : null}
        </div>
      ) : null}
      {open ? <Viewer path={open} host={run.host} onClose={() => setOpen(null)} /> : null}
    </>
  );
}
