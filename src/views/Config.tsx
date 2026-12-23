// Config (DESIGN §5.6): a section nav, a form for the section's common keys or its YAML, the reviewed diff, and the
// check. Saving is a reviewed diff:
//   1. form and YAML changes become dotted-path edit ops (lib/yamlops.ts);
//   2. the studio applies them without writing (`write: false`) and returns the diff;
//   3. Save sends `write: true` with the sha256 of the file as read. If the file changed on HPC since, the save is
//      refused, and the edits can be re-applied to the new file.
// The studio applies the ops with ruamel, so comments, anchors and flow lists survive. The check runs on HPC (slow:
// it imports torch), so it runs 3 s after the last edit, on the edited text, and on demand.

import type { ComponentChildren } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { api, ApiError, errorText } from '../api/client';
import type { Approval, CheckResult, ConfigText, EditOp, Finding, RunSnapshot } from '../api/types.gen';
import { DiffView } from '../components/DiffView';
import { Cli, ErrorNote, Spinner, toast } from '../components/ui';
import { displayValue, FORMS, parseInput, type FieldSpec } from '../lib/configforms';
import { editablePath, type Experiment } from '../lib/experiments';
import { ago, shq } from '../lib/format';
import {
  applyOps, deepEqual, deleteAt, getAt, isGen1, isObj, pathString, sections, sectionText, setAt, spliceSection,
  touchedSections, type Path, type Section,
} from '../lib/yamlops';
import { dumpSection, parseConfig } from '../lib/yamlparse';
import { report } from '../state/report';
import { fieldRequest } from '../state/configFocus';
import { draftKey, drafts, dropDraft, opsOf, putDraft, type Draft } from '../state/drafts';
import { now } from '../state/store';

function newDraft(base: ConfigText): Draft {
  const v = parseConfig(base.text);
  return { host: base.host, path: base.path, base, baseValue: v, value: v, yaml: {} };
}

const PREVIEW_MS = 700;
const CHECK_MS = 3000;

function findingsAt(check: CheckResult | null, path: Path): Finding[] {
  const p = pathString(path);
  return (check?.findings ?? []).filter((f) => f.where === p || f.where.startsWith(`${p}.`));
}

function FindingNotes({ findings }: { findings: Finding[] }) {
  if (!findings.length) return null;
  return (
    <>
      {findings.map((f, i) => (
        <div class={`fmsg ${f.severity === 'error' ? 'e' : f.severity === 'warning' ? 'w' : 'i'}`} key={i}>
          <span class="t">{f.message}</span>
          {f.fix ? <code class="small">{f.fix}</code> : null}
        </div>
      ))}
    </>
  );
}

// ---------------------------------------------------------------------------
// A form field
// ---------------------------------------------------------------------------

function Field({ spec, d, check, readOnly, onChange }: {
  spec: FieldSpec;
  d: Draft;
  check: CheckResult | null;
  readOnly: boolean;
  onChange: (path: Path, value: unknown, remove?: boolean) => void;
}) {
  const value = getAt(d.value, spec.path);
  const base = getAt(d.baseValue, spec.path);
  const changed = !deepEqual(value, base);
  const [raw, setRaw] = useState(displayValue(value));
  const [err, setErr] = useState<string | null>(null);
  const id = `f-${pathString(spec.path)}`;
  const guide = `field:${pathString(spec.path)}`; // Claude's guide can point here (DESIGN §5.10)

  // Follow outside changes (discard, re-read, YAML) without fighting what's being typed.
  useEffect(() => {
    const p = parseInput(spec.kind, raw);
    if ('error' in p || !deepEqual(p.value, value)) {
      setRaw(displayValue(value));
      setErr(null);
    }
  }, [JSON.stringify(value)]);

  const notes = findingsAt(check, spec.path);
  const worst = notes.some((f) => f.severity === 'error') ? ' has-e' : notes.some((f) => f.severity === 'warning')
    ? ' has-w' : '';
  const label = (
    <label for={id}>
      <span>{spec.label}{changed ? <span class="changed" title="Changed, not saved"> ●</span> : null}</span>
      <span class="k">{spec.path[spec.path.length - 1]}</span>
    </label>
  );
  const reset = changed && !readOnly ? (
    <button type="button" class="linkbtn small" onClick={() => onChange(spec.path, base, base === undefined)}>
      undo</button>
  ) : null;

  if (spec.kind === 'bool') {
    return (
      <div class={`field${spec.wide ? ' wide' : ''}${worst}`} data-guide={guide}>
        <label class="toggle">
          <input id={id} type="checkbox" checked={value === true} disabled={readOnly}
            onChange={(e) => onChange(spec.path, (e.currentTarget as HTMLInputElement).checked)} />
          {spec.label}{changed ? <span class="changed"> ●</span> : null}
          <span class="k faint mono small">{spec.path[spec.path.length - 1]}</span>
          {reset}
        </label>
        {spec.help ? <span class="help">{spec.help}</span> : null}
        <FindingNotes findings={notes} />
      </div>
    );
  }
  if (spec.kind === 'select') {
    const cur = displayValue(value);
    const opts = spec.options ?? [];
    return (
      <div class={`field${spec.wide ? ' wide' : ''}${worst}`} data-guide={guide}>
        {label}
        <select id={id} value={cur} disabled={readOnly}
          onChange={(e) => onChange(spec.path, (e.currentTarget as HTMLSelectElement).value)}>
          {value === undefined ? <option value="">(not set)</option> : null}
          {cur && !opts.includes(cur) ? <option value={cur}>{cur}</option> : null}
          {opts.map((o) => <option key={o} value={o}>{o}</option>)}
        </select>
        <span class="row">{spec.help ? <span class="help grow">{spec.help}</span> : null}{reset}</span>
        <FindingNotes findings={notes} />
      </div>
    );
  }
  return (
    <div class={`field${spec.wide ? ' wide' : ''}${worst}${err ? ' has-e' : ''}`} data-guide={guide}>
      {label}
      <input id={id} type="text" value={raw} disabled={readOnly} spellcheck={false}
        inputMode={spec.kind === 'int' ? 'numeric' : spec.kind === 'float' ? 'decimal' : undefined}
        placeholder={value === undefined ? 'not set' : undefined}
        onInput={(e) => {
          const r = (e.currentTarget as HTMLInputElement).value;
          setRaw(r);
          if (r.trim() === '' && base === undefined) {
            setErr(null);
            onChange(spec.path, undefined, true);
            return;
          }
          const p = parseInput(spec.kind, r);
          if ('error' in p) {
            setErr(p.error);
            return;
          }
          if (spec.min !== undefined && typeof p.value === 'number' && p.value < spec.min) {
            setErr(`At least ${spec.min}`);
            return;
          }
          setErr(null);
          onChange(spec.path, p.value);
        }} />
      <span class="row">{err ? <span class="help err-text grow">{err}</span> :
        spec.help ? <span class="help grow">{spec.help}</span> : <span class="grow" />}{reset}</span>
      <FindingNotes findings={notes} />
    </div>
  );
}

// ---------------------------------------------------------------------------
// YAML, read-only and editable
// ---------------------------------------------------------------------------

/** Token spans for one YAML line: keys, strings, numbers, comments. Text only, no HTML. */
function YamlLine({ line }: { line: string }) {
  const hash = line.search(/(^|\s)#/);
  const code = hash >= 0 ? line.slice(0, hash) : line;
  const comment = hash >= 0 ? line.slice(hash) : '';
  const m = /^(\s*-?\s*)([\w./-]+)(\s*:)(.*)$/.exec(code);
  let body;
  if (m) {
    const val = m[4]!;
    const cls = /^\s*[-+]?[\d.]+(e[-+]?\d+)?\s*$/i.test(val) || /^\s*(true|false|null|~)\s*$/i.test(val) ? 'yn' : 'ys';
    body = <>{m[1]}<span class="yk">{m[2]}</span>{m[3]}<span class={cls}>{val}</span></>;
  } else body = <>{code}</>;
  return <>{body}{comment ? <span class="yc">{comment}</span> : null}</>;
}

function YamlView({ lines, first }: { lines: string[]; first: number }) {
  return (
    <div class="code" style={{ maxHeight: '60vh' }}>
      {lines.map((line, i) => (
        <div class="yl" key={first + i}><span class="ln">{first + i + 1}</span><YamlLine line={line} /></div>
      ))}
    </div>
  );
}

function yamlError(d: Draft, sec: Section | undefined, text: string): string | null {
  try {
    const parsed = parseConfig(sec ? spliceSection(d.base.text, sec, text) : `${d.base.text}\n${text}`);
    if (!isObj(parsed)) return 'The config must be a mapping of sections.';
    return null;
  } catch (e) {
    const err = e as { reason?: string; message?: string; mark?: { line: number; column: number } };
    const at = err.mark && sec ? ` (line ${err.mark.line - sec.start + 1}, column ${err.mark.column + 1})` : '';
    return `${err.reason ?? (err.message ?? String(e)).split('\n')[0]}${at}`;
  }
}

// ---------------------------------------------------------------------------
// The editor
// ---------------------------------------------------------------------------

type CheckState = { result: CheckResult; at: number; of: 'edits' | 'file'; stamp: string } | null;

function Editor({ d, readOnly, readOnlyWhy, asked }: {
  d: Draft;
  readOnly: boolean;
  readOnlyWhy: ComponentChildren;
  /** Pending edit approvals for this file (Claude asked; a person decides in Approvals). */
  asked: Approval[];
}) {
  const ops = opsOf(d);
  const stamp = JSON.stringify(ops);
  const secs = useMemo(() => sections(d.base.text), [d.base.text]);
  const keys = useMemo(() => {
    const ks = secs.map((s) => s.key);
    if (isObj(d.value)) for (const k of Object.keys(d.value)) if (!ks.includes(k)) ks.push(k);
    return ks;
  }, [secs, d.value]);
  const [sel, setSel] = useState<string | null>(() => (keys.includes('trainer') ? 'trainer' : keys[0] ?? null));
  const [preview, setPreview] = useState<{ diff: string; stamp: string } | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [previewErr, setPreviewErr] = useState<unknown>(null);
  const [check, setCheck] = useState<CheckState>(null);
  const [checking, setChecking] = useState<null | 'edits' | 'file' | 'deep'>(null);
  const [checkErr, setCheckErr] = useState<unknown>(null);
  const [saving, setSaving] = useState(false);
  const [saveErr, setSaveErr] = useState<unknown>(null);
  const [conflict, setConflict] = useState(false);
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);
  const checkSeq = useRef(0);
  const touched = touchedSections(ops);
  const sec = secs.find((s) => s.key === sel);
  const editingYaml = sel !== null && d.yaml[sel] !== undefined;
  const yamlErr = editingYaml && sel ? yamlError(d, sec, d.yaml[sel]!) : null;
  const conflictErr = (e: unknown) => e instanceof ApiError && e.code === 'conflict';

  // Another view asked for a field ("Edit train_batch_size"): open its section, then scroll to it and focus it.
  const req = fieldRequest.value;
  useEffect(() => {
    if (!req) return;
    const top = req.path.split('.')[0]!;
    if (keys.includes(top)) setSel(top);
    const t = setTimeout(() => {
      fieldRequest.value = null;
      const el = document.querySelector<HTMLElement>(`[data-guide="field:${CSS.escape(req.path)}"]`);
      if (!el) return;
      el.scrollIntoView({ block: 'center' });
      el.querySelector<HTMLElement>('input, select, textarea')?.focus();
    }, 60);
    return () => clearTimeout(t);
  }, [req]);

  // The diff, from the studio, shortly after each change.
  useEffect(() => {
    const my = ++seq.current;
    setPreviewErr(null);
    if (!ops.length) {
      setPreview(null);
      setPreviewing(false);
      return;
    }
    setPreviewing(true);
    const t = setTimeout(async () => {
      try {
        const r = await api.editConfig({ path: d.path, host: d.host, ops, write: false, check: false,
          if_sha256: d.base.sha256 });
        if (my === seq.current) setPreview({ diff: r.diff, stamp });
      } catch (e) {
        if (my !== seq.current) return;
        if (conflictErr(e)) setConflict(true);
        else setPreviewErr(e);
      }
      if (my === seq.current) setPreviewing(false);
    }, PREVIEW_MS);
    return () => clearTimeout(t);
  }, [stamp, d.base.sha256]);

  // The check of the edited text, 3 s after the last change (it runs on HPC and can take 10-30 s).
  const runCheck = async (what: 'edits' | 'file' | 'deep') => {
    const my = ++checkSeq.current;
    setChecking(what);
    setCheckErr(null);
    try {
      const result = what === 'edits'
        ? (await api.editConfig({ path: d.path, host: d.host, ops, write: false, check: true,
          if_sha256: d.base.sha256 })).check
        : await api.checkConfig({ path: d.path, host: d.host, deep: what === 'deep' });
      if (my === checkSeq.current && result) {
        setCheck({ result, at: Date.now(), of: what === 'edits' ? 'edits' : 'file', stamp });
      }
    } catch (e) {
      if (my !== checkSeq.current) return;
      if (conflictErr(e)) setConflict(true);
      else setCheckErr(e);
    }
    if (my === checkSeq.current) setChecking(null);
  };
  useEffect(() => {
    if (!ops.length || readOnly) return;
    const t = setTimeout(() => void runCheck('edits'), CHECK_MS);
    return () => clearTimeout(t);
  }, [stamp]);

  const update = (value: unknown, yaml = d.yaml) => putDraft({ ...d, value, yaml });
  const onField = (path: Path, value: unknown, remove = false) =>
    update(remove ? deleteAt(d.value, path) : setAt(d.value, path, value));

  const openYaml = () => {
    if (!sel) return;
    const text = touched.has(sel) || !sec ? dumpSection(sel, isObj(d.value) ? d.value[sel] : undefined)
      : sectionText(d.base.text, sec);
    update(d.value, { ...d.yaml, [sel]: text });
  };
  const closeYaml = () => {
    if (!sel) return;
    const { [sel]: _closed, ...rest } = d.yaml;
    update(d.value, rest);
  };
  const onYaml = (text: string) => {
    if (!sel) return;
    const yaml = { ...d.yaml, [sel]: text };
    let value = d.value;
    try {
      const parsed = parseConfig(sec ? spliceSection(d.base.text, sec, text) : `${d.base.text}\n${text}`);
      if (isObj(parsed) && isObj(d.value) && isObj(d.baseValue)) {
        const next: Record<string, unknown> = { ...d.value };
        if (sel in parsed) next[sel] = parsed[sel];
        else delete next[sel];
        for (const k of Object.keys(parsed)) if (!(k in d.baseValue) && k !== sel) next[k] = parsed[k];
        value = next;
      }
    } catch {
      /* keep the last value that parsed; the error shows under the text */
    }
    update(value, yaml);
  };

  const save = async () => {
    setSaving(true);
    setSaveErr(null);
    try {
      const r = await api.editConfig({ path: d.path, host: d.host, ops, write: true, if_sha256: d.base.sha256,
        check: true });
      const fresh = await api.readConfig(d.path, d.host);
      putDraft(newDraft(fresh));
      setPreview(null);
      if (r.check) setCheck({ result: r.check, at: Date.now(), of: 'file', stamp: '[]' });
      toast(r.written ? `Saved ${d.path}` : 'Nothing to save: the file already says that');
    } catch (e) {
      if (conflictErr(e)) setConflict(true);
      else setSaveErr(e);
    }
    setSaving(false);
  };

  const reread = async (keepEdits: boolean) => {
    setBusy(true);
    try {
      const fresh = await api.readConfig(d.path, d.host);
      const nd = newDraft(fresh);
      if (keepEdits) nd.value = applyOps(nd.baseValue, ops);
      putDraft(nd);
      setConflict(false);
      setPreview(null);
      if (keepEdits) toast(`Re-read ${d.path}; your ${ops.length} change${ops.length === 1 ? '' : 's'} re-applied`);
    } catch (e) {
      toast(errorText(e), true);
    }
    setBusy(false);
  };

  const form = sel ? FORMS[sel] : undefined;
  const visible = (form?.groups ?? []).map((g) => ({
    ...g,
    fields: g.fields.filter((f) => f.always || getAt(d.value, f.path) !== undefined ||
      getAt(d.baseValue, f.path) !== undefined),
  })).filter((g) => g.fields.length);
  const sectionFindings = (k: string) => (check?.result.findings ?? []).filter((f) => f.where.split('.')[0] === k);
  const previewCurrent = preview !== null && preview.stamp === stamp;
  const checkStale = check !== null && check.of === 'edits' && check.stamp !== stamp;

  return (
    <div class="cfg">
      <nav class="secnav" aria-label="Config sections">
        <button type="button" aria-current={sel === null ? 'true' : undefined} onClick={() => setSel(null)}>
          whole file</button>
        {keys.map((k) => {
          const n = sectionFindings(k);
          const errs = n.filter((f) => f.severity === 'error').length;
          return (
            <button type="button" key={k} aria-current={sel === k ? 'true' : undefined} onClick={() => setSel(k)}>
              <span>{k}{touched.has(k) ? <span class="changed" title="Unsaved changes"> ●</span> : null}</span>
              {n.length ? <span class={`badge ${errs ? 'err' : 'warn'}`} aria-label={`${n.length} findings`}>{n.length}
              </span> : null}
            </button>
          );
        })}
      </nav>

      <div class="form" style={{ minWidth: 0 }}>
        {readOnly ? <div class="banner info"><div class="bx">{readOnlyWhy}</div></div> : null}
        {sel === null ? (
          <>
            <div class="panel-h" style={{ marginBottom: 0 }}>
              <h2>Whole file</h2>
            </div>
            <YamlView lines={d.base.text.split('\n')} first={0} />
            <p class="small muted">Pick a section to edit it.</p>
          </>
        ) : (
          <>
            <div>
              <h2>{form?.title ?? sel}</h2>
              <p class="muted small" style={{ margin: '4px 0 0' }}>
                {editingYaml ? 'Editing this section as YAML. Edits are applied key by key, so the file’s comments '
                  + 'on unchanged lines stay; comments typed here are not kept.' :
                  visible.length ? form?.note ?? 'Common settings as a form; the rest is in the YAML below.' :
                    'No form for this section: edit it as YAML. The check covers it the same way.'}
              </p>
            </div>
            {!editingYaml ? visible.map((g, gi) => (
              <div class="panel" key={gi}>
                {g.title ? <h3 style={{ marginBottom: '10px' }}>{g.title}</h3> : null}
                <div class="fgroup">
                  {g.fields.map((f) => (
                    <Field key={pathString(f.path)} spec={f} d={d} check={check?.result ?? null} readOnly={readOnly}
                      onChange={onField} />
                  ))}
                </div>
              </div>
            )) : null}
            {editingYaml ? (
              <div class="col">
                <textarea class="yaml-edit" spellcheck={false} aria-label={`${sel} as YAML`} value={d.yaml[sel!]}
                  rows={Math.min(30, Math.max(8, (d.yaml[sel!] ?? '').split('\n').length + 1))}
                  onInput={(e) => onYaml((e.currentTarget as HTMLTextAreaElement).value)} />
                {yamlErr ? <div class="fmsg e"><span class="t">{yamlErr}</span>
                  <span>The last version that parsed is what the diff shows.</span></div> : null}
                <div class="row">
                  <button type="button" class="btn" disabled={Boolean(yamlErr)} onClick={closeYaml}>
                    {visible.length ? 'Back to the form' : 'Done'}</button>
                  {touched.has(sel!) ? (
                    <button type="button" class="btn ghost" onClick={() => {
                      const { [sel!]: _closed, ...rest } = d.yaml;
                      const base = isObj(d.baseValue) ? d.baseValue[sel!] : undefined;
                      update(base === undefined ? deleteAt(d.value, [sel!]) : setAt(d.value, [sel!], base), rest);
                    }}>Undo this section's changes</button>
                  ) : null}
                </div>
              </div>
            ) : (
              <div class="col">
                <div class="panel-h" style={{ marginBottom: 0 }}>
                  <h3>YAML</h3>
                  <button type="button" class="btn small" disabled={readOnly} onClick={openYaml}>Edit as YAML</button>
                </div>
                {sec ? <YamlView lines={d.base.text.split('\n').slice(sec.start, sec.end)} first={sec.start} /> :
                  <p class="small muted">Not in the file yet: it is added on save.</p>}
                {touched.has(sel!) ? <p class="small muted">As in the file on HPC; this section's unsaved changes
                  are in the diff.</p> : null}
              </div>
            )}
          </>
        )}
      </div>

      <div class="col cfg-yaml" style={{ gap: '14px' }}>
        {asked.length ? (
          <div class="banner warn">
            <div class="bx">
              <span class="lead">{asked.length === 1 ? 'An edit to this file is' : `${asked.length} edits to this file are`}
                {' '}waiting in Approvals.</span>
              <span class="detail">Saving here changes the file, so {asked.length === 1 ? 'it' : 'they'} would then
                fail safely and need asking again.</span>
              <div class="acts"><a class="btn" href="#approvals">Review</a></div>
            </div>
          </div>
        ) : null}
        {conflict ? (
          <div class="banner err" role="alert">
            <div class="bx">
              <span class="lead">The file changed on HPC since you opened it.</span>
              <span class="detail">Nothing was written. Re-read it and re-apply your changes to the new version,
                or start over from it.</span>
              <div class="acts">
                <button type="button" class="btn primary" disabled={busy} onClick={() => void reread(true)}>
                  Re-read and re-apply {ops.length} change{ops.length === 1 ? '' : 's'}</button>
                <button type="button" class="btn" disabled={busy} onClick={() => void reread(false)}>
                  Discard mine</button>
              </div>
            </div>
          </div>
        ) : null}
        <div class="panel col" data-guide="panel:changes">
          <div class="panel-h" style={{ marginBottom: 0 }}>
            <h2>Changes</h2>
            <span class="src">{ops.length ? `${ops.length} unsaved` : `same as the file on ${d.host}`}</span>
          </div>
          {!ops.length ? (
            <div class="row">
              <span class="small muted grow">No unsaved changes.</span>
              <button type="button" class="btn small" disabled={busy} onClick={() => void reread(false)}>
                Re-read from {d.host}</button>
            </div>
          ) : (
            <>
              <ul class="ops">
                {ops.map((o: EditOp, i) => (
                  <li key={i}><code>{o.op === 'delete' ? `delete ${o.path}` :
                    `${o.path} = ${JSON.stringify(o.value)?.slice(0, 80)}`}</code></li>
                ))}
              </ul>
              {previewing && !previewCurrent ? <p class="row small muted"><Spinner /> Applying to the file on
                {' '}{d.host}…</p> : null}
              <ErrorNote error={previewErr} />
              {preview ? <DiffView diff={preview.diff || '(no change to the text)'} /> : null}
              <ErrorNote error={saveErr} />
              <div class="row">
                <button type="button" class="btn primary" data-guide="button:save" disabled={readOnly || saving ||
                  !previewCurrent || Boolean(yamlErr) || conflict} onClick={() => void save()}>
                  {saving ? 'Saving…' : 'Save'}</button>
                <button type="button" class="btn" data-guide="button:discard" disabled={saving} onClick={() => {
                  report('draft.discarded', `Discarded ${ops.length} unsaved change${ops.length === 1 ? '' : 's'} to `
                    + d.path, { key: `draft:${draftKey(d.host, d.path)}`, path: d.path, host: d.host });
                  putDraft(newDraft(d.base));
                }}>Discard</button>
                {!previewCurrent && !previewing ? <span class="small muted">Waiting for the diff…</span> : null}
              </div>
              <p class="small muted">Save writes exactly this diff, and only if the file on HPC is still the one
                you opened.</p>
            </>
          )}
        </div>

        <div class="panel col">
          <div class="panel-h" style={{ marginBottom: 0 }}>
            <h2>Check</h2>
            <span class="src">
              {checking ? `checking ${checking === 'edits' ? 'your edits' : 'the saved file'} on ${d.host}…` :
                check ? `checked ${ago(check.at, now.value)} · ${check.of === 'edits' ? 'your edits' : 'the saved file'}`
                  + (checkStale ? ' · edited since' : '') : ops.length ? 'runs 3 s after you stop typing' :
                  'not checked yet'}
            </span>
          </div>
          <div class="row">
            <button type="button" class="btn primary" disabled={checking !== null}
              onClick={() => void runCheck(ops.length ? 'edits' : 'file')}>Check</button>
            <button type="button" class="btn" disabled={checking !== null || ops.length > 0}
              title={ops.length ? 'Builds the model from the saved file: save first' : 'Builds the model: slower'}
              onClick={() => void runCheck('deep')}>Deep check</button>
            {checking ? <Spinner /> : null}
          </div>
          {checking ? <p class="small muted">The check runs on HPC; importing torch there can take 10–30 s.</p> : null}
          <ErrorNote error={checkErr} />
          {check ? (
            check.result.findings.length ? (
              <div class="finds">
                {check.result.findings.map((f, i) => (
                  <div class={`find ${f.severity}`} key={i}>
                    <span class="sev">{f.severity.toUpperCase()}</span>
                    <button type="button" class="where linkbtn"
                      onClick={() => setSel(keys.includes(f.where.split('.')[0]!) ? f.where.split('.')[0]! : null)}>
                      {f.where}</button>
                    <span class="msg">{f.message}</span>
                    {f.fix ? <span class="fix"><code>{f.fix}</code></span> : null}
                  </div>
                ))}
              </div>
            ) : <div class="allclear">✓ No problems found</div>
          ) : null}
          <Cli cmd={check?.result.cli ?? `credit check -c ${shq(d.path)}`} />
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------

export function Config({ x, run }: { x: Experiment; run: RunSnapshot }) {
  const { path, snapshot } = editablePath(x, run);
  const host = run.host;
  const d = path ? drafts.value[draftKey(host, path)] : undefined;
  const [error, setError] = useState<unknown>(null);
  const [converting, setConverting] = useState(false);
  const [convertErr, setConvertErr] = useState<unknown>(null);

  useEffect(() => {
    if (!path || d) return;
    setError(null);
    api.readConfig(path, host).then((c) => putDraft(newDraft(c)), setError);
  }, [path, host]);

  if (!path) return <div class="empty">No config recorded for this experiment.</div>;
  if (!d) {
    return error ? (
      <div class="col">
        <ErrorNote error={error} />
        <div><button type="button" class="btn" onClick={() => {
          setError(null);
          dropDraft(host, path);
          api.readConfig(path, host).then((c) => putDraft(newDraft(c)), setError);
        }}>Try again</button></div>
      </div>
    ) : <p class="row muted"><Spinner /> Reading <code>{path}</code> from {host}…</p>;
  }

  let parsedOk = true;
  try {
    parseConfig(d.base.text);
  } catch {
    parsedOk = false;
  }
  const gen1 = parsedOk && isGen1(d.baseValue);
  let why: ComponentChildren = null;
  if (snapshot) {
    why = <><span class="lead">This is the copy of the config a run was submitted with.</span>
      <span class="detail">It lives in the run's records and isn't edited. Edit the experiment's own config, or
        resume with a changed one (Launch…).</span></>;
  } else if (gen1) {
    why = (
      <>
        <span class="lead">A gen1 config: read-only here.</span>
        <span class="detail">Convert it to gen2 first; <code>credit check</code> skips gen1 configs, so a clean check
          only means something after converting.</span>
        <div class="acts">
          <button type="button" class="btn" disabled={converting} onClick={async () => {
            setConverting(true);
            setConvertErr(null);
            try {
              const r = await api.convertConfig({ path, host });
              toast(`Converted to ${r.path}`);
            } catch (e) {
              setConvertErr(e);
            }
            setConverting(false);
          }}>{converting ? 'Converting…' : 'Convert…'}</button>
          <Cli always cmd={`credit convert -c ${shq(path)} -y`} />
        </div>
        <ErrorNote error={convertErr} />
      </>
    );
  }
  if (!parsedOk) {
    return (
      <div class="col">
        <div class="fmsg e"><span class="t">This file doesn't parse as YAML, so it can only be fixed on HPC.</span></div>
        <YamlView lines={d.base.text.split('\n')} first={0} />
        <Cli cmd={`credit check -c ${shq(path)}`} />
      </div>
    );
  }
  const asked = x.approvals.filter((a) => a.action === 'edit_config' && a.args.path === path);
  const liveTrain = x.train && ['running', 'queued'].includes(x.train.state) ? x.train : null;
  return (
    <>
      {liveTrain && !snapshot && !gen1 ? (
        <p class="small muted" style={{ margin: 0 }}>Training is {liveTrain.state}: edits apply to the next submit or
          resume, not to the job that's {liveTrain.state === 'running' ? 'running' : 'waiting'}.</p>
      ) : null}
      <Editor key={draftKey(host, path)} d={d} readOnly={snapshot || gen1} readOnlyWhy={why} asked={asked} />
    </>
  );
}
