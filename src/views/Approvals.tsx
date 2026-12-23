// Approvals (DESIGN §5.11): actions Claude (or any MCP client) asked for. Nothing happens until a person approves
// here; only this browser session can. What the card shows is built by the studio from the plan, the files and the
// run, not from the request's own words, and the plan is pinned: if it changed, approving fails and nothing runs.

import { useState } from 'preact/hooks';
import { api, errorText } from '../api/client';
import { PlanView } from '../components/PlanView';
import { TypedConfirm } from '../components/SubmitConfirm';
import { budgetLine, confirmAmount, isPerPlanRefusal } from '../lib/budget';
import { DiffView } from '../components/DiffView';
import { Cli, ErrorNote, toast } from '../components/ui';
import { ago, amount, dateTime, relative, toNum } from '../lib/format';
import {
  approvals, enableNotifications, experiments, loadApprovals, loadRuns, notifyPermission, now,
} from '../state/store';
import { defaultTab, type Tab } from '../lib/experiments';
import { href } from '../lib/router';
import type { Approval } from '../api/types.gen';

function who(a: Approval): string {
  const r = a.requested_by ?? 'unknown';
  return r === 'mcp' ? 'an MCP client' : r;
}

/** The experiment a pending or running approval concerns (the studio matches them), for a link back to it. */
function experimentLink(a: Approval): { key: string; name: string; tab: Tab } | null {
  const ex = experiments.value.find((x) => x.approvals.some((p) => p.approval_id === a.approval_id));
  return ex ? { key: ex.key, name: ex.name, tab: defaultTab(ex) } : null;
}

function ApprovalCard({ a }: { a: Approval }) {
  const s = a.summary ?? {};
  const plan = s.plan ?? null;
  const gpu = toNum(s.gpu_hours ?? plan?.gpu_hours_estimate ?? null);
  const b = plan ? budgetLine(plan) : null;
  const want = gpu !== null && Number.isFinite(gpu) ? confirmAmount(gpu) : null;
  const needsTyped = plan !== null && want !== null && (isPerPlanRefusal(a.error) || Boolean(b?.overPlan));
  const [typed, setTyped] = useState('');
  const [busy, setBusy] = useState<'approve' | 'reject' | null>(null);
  const [error, setError] = useState<unknown>(null);
  const pending = a.state === 'pending';
  const link = experimentLink(a);

  const decide = async (decision: 'approve' | 'reject') => {
    setError(null);
    let body = {};
    if (decision === 'approve' && needsTyped) {
      if (Number(typed.trim()) !== want) {
        setError(new Error(`Type ${want} to approve a plan over the per-plan budget.`));
        return;
      }
      body = { confirm_gpu_hours: want };
    }
    setBusy(decision);
    try {
      const r = await api.decide(a.approval_id, decision, body);
      if (r.state === 'failed') toast(`Approved, but it failed: ${r.error?.message ?? 'unknown error'}`, true);
      else if (r.state === 'done') toast('Approved and done');
      else if (r.state === 'rejected') toast('Rejected');
      else if (r.state === 'pending' && r.error) setError(new Error(r.error.message));
    } catch (e) {
      setError(e);
    }
    setBusy(null);
    void loadApprovals();
    void loadRuns();
  };

  return (
    <article class={`appr-card ${a.state}`} aria-labelledby={`appr-${a.approval_id}`}
      data-guide={`approval:${a.approval_id}`}>
      <div class="row">
        <h3 id={`appr-${a.approval_id}`} class="grow">{s.title ?? a.action}</h3>
        <span class={`pill ${pending ? 'queue' : a.state === 'done' ? 'done' : a.state === 'failed' ? 'fail' : 'todo'}`}>
          {a.state}</span>
      </div>
      <div class="appr-meta">
        <span>asked by <b>{who(a)}</b></span>
        <span>{ago(a.created_at, now.value)} ({dateTime(a.created_at)})</span>
        <span>on {a.host}</span>
        {pending ? <span>expires {relative(a.expires_at, now.value)}</span> : null}
        {a.decided_by ? <span>decided by {a.decided_by} {a.decided_at ? ago(a.decided_at, now.value) : ''}</span> : null}
        {link ? <a href={href({ view: 'exp', key: link.key, tab: link.tab })}>{link.name}</a> : null}
        <code class="faint">{a.approval_id}</code>
      </div>

      {plan ? <PlanView plan={plan} /> : null}
      {s.diff ? <DiffView diff={s.diff} /> : null}
      {a.action === 'cancel_run' ? (
        <div class="col">
          <span>Run <code>{String(s.run_id ?? a.args.run_id ?? '')}</code>, scope {String(s.scope ?? 'all')}.
            Live jobs when this was asked: {s.jobs?.length ? s.jobs.map((j) => <code key={j}> {j}</code>) : ' none'}.
          </span>
          <span class="small muted">Approving cancels whatever is live at that moment.</span>
        </div>
      ) : null}
      {a.action === 'adopt_run' || a.action === 'copy_template' || a.action === 'convert_config' ? (
        <dl class="kv">
          {Object.entries(s.args ?? a.args).map(([k, v]) => [
            <dt key={`k${k}`}>{k}</dt>,
            <dd key={`v${k}`}><code>{typeof v === 'string' ? v : JSON.stringify(v)}</code></dd>,
          ])}
        </dl>
      ) : null}

      {a.error && a.error.code === 'conflict' && a.action !== 'start_run' ? (
        <div class="fmsg e" role="alert">
          <span class="t">The file changed after this was asked (saved from here or on HPC), so nothing was written.</span>
          <span>Ask {who(a)} to make the edit again against the current file.</span>
        </div>
      ) : a.error ? (
        <>
          <ErrorNote error={new Error(a.error.message)} />
          {a.error.fix ? <p class="small muted">{a.error.fix}</p> : null}
        </>
      ) : null}
      {a.state === 'done' && a.result ? (
        <details>
          <summary>Result</summary>
          <pre class="tb">{JSON.stringify(a.result, null, 2)}</pre>
        </details>
      ) : null}

      {pending || a.state === 'running' ? (
        <div class="appr-acts">
          {needsTyped && pending && want !== null ? (
            <TypedConfirm id={`typed-${a.approval_id}`} want={want} value={typed} onInput={setTyped}
              note={`Over the per-plan budget${b ? ` (${b.text})` : ''}`} />
          ) : null}
          <button type="button" class="btn primary" disabled={!pending || busy !== null}
            onClick={() => void decide('approve')}>
            {busy === 'approve' || a.state === 'running' ? 'Running…' :
              a.action === 'start_run' ? `Approve and submit${gpu !== null ? ` (~${amount(gpu)} GPU-h)` : ''}` : 'Approve'}
          </button>
          <button type="button" class="btn" disabled={!pending || busy !== null}
            onClick={() => void decide('reject')}>Reject</button>
        </div>
      ) : null}
      <ErrorNote error={error} />
    </article>
  );
}

export function Approvals() {
  const list = approvals.value;
  const open = list.filter((a) => a.state === 'pending' || a.state === 'running');
  const recent = list.filter((a) => !(a.state === 'pending' || a.state === 'running')).slice(0, 20);
  const perm = notifyPermission.value;
  return (
    <section class="work" aria-labelledby="appr-h">
      <div class="xhead">
        <div class="col">
          <h1 id="appr-h">Approvals</h1>
          <p class="muted small">Requests from Claude (or any MCP client) to submit, cancel or adopt runs, or to write
            configs. Nothing happens until you approve it here, and only this browser session can.</p>
        </div>
        {perm === 'default' ? (
          <button type="button" class="btn small" onClick={async () => {
            try {
              await enableNotifications();
            } catch (e) {
              toast(errorText(e), true);
            }
          }}>Notify me of new requests</button>
        ) : null}
      </div>
      <div class="appr">
        {!open.length ? (
          <div class="empty">
            <b>Nothing waiting.</b>
            <span>When Claude asks to start a run or change a config, it shows up here.</span>
            <Cli always cmd="credit-mcp serve" title="Claude connects with this (see the credit-mcp README)" />
          </div>
        ) : open.map((a) => <ApprovalCard key={a.approval_id} a={a} />)}
      </div>
      {recent.length ? (
        <>
          <h2>Recent</h2>
          <div class="appr">{recent.map((a) => <ApprovalCard key={a.approval_id} a={a} />)}</div>
        </>
      ) : null}
    </section>
  );
}
