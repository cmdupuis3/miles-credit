// Small shared pieces. Server text is always rendered as text (JSX children / textContent), never as HTML.

import { signal } from '@preact/signals';
import type { ComponentChildren, TargetedEvent } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { ApiError } from '../api/client';
import type { Tone } from '../lib/experiments';
import { showCommands } from '../state/prefs';
import { report } from '../state/report';

// ---- copy ------------------------------------------------------------------------

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Older browsers, or a page without clipboard permission: a hidden textarea and execCommand.
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.className = 'sr-only';
    document.body.append(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand('copy');
    } catch {
      ok = false;
    }
    ta.remove();
    return ok;
  }
}

export function CopyButton({ text, label = 'copy', onCopied }: { text: string; label?: string;
  onCopied?: () => void }) {
  const [done, setDone] = useState(false);
  return (
    <button type="button" class="copy" aria-label={`Copy ${text}`}
      onClick={async () => {
        if (await copyText(text)) {
          onCopied?.();
          setDone(true);
          setTimeout(() => setDone(false), 1400);
        }
      }}>
      {done ? 'copied' : label}
    </button>
  );
}

/** The CLI equivalent, with a copy button (DESIGN §2.1). Shown only when "Show commands" is on, unless `always`: the
 * one place an action shows its command (its dialog or plan), and commands that are the only way to do something
 * (setup steps, verbs the studio doesn't have yet). */
export function Cli({ cmd, title, always }: { cmd: string | null | undefined; title?: string; always?: boolean }) {
  if (!cmd || (!always && !showCommands.value)) return null;
  return (
    <span class="cli" title={title ?? 'The equivalent command'}>
      <span>{cmd}</span>
      {/* Claude hears of it: the person may be about to run this in a terminal (DESIGN §5.10). */}
      <CopyButton text={cmd} onCopied={() => report('cli.copied', `Copied the command: ${cmd}`,
        { key: `cli:${cmd}`, data: { command: cmd.slice(0, 2000) } })} />
    </span>
  );
}

// ---- states ------------------------------------------------------------------------

export function Pill({ tone, children, title }: { tone: Tone; children: ComponentChildren; title?: string }) {
  return <span class={`pill ${tone}`} title={title}>{children}</span>;
}

/** The rail's state dot. The label next to it always carries the state too: colour is never the only signal. */
export function StateDot({ tone }: { tone: Tone }) {
  return <span class={`sdot ${tone}`} aria-hidden="true" />;
}

export function StaleBadge({ children }: { children: ComponentChildren }) {
  return <span class="stale-badge">{children}</span>;
}

// ---- errors ------------------------------------------------------------------------

/** A verb error: its message and fix inline (DESIGN §5.13). */
export function ErrorNote({ error, cli }: { error: unknown; cli?: string | null }) {
  if (!error) return null;
  const e = error instanceof ApiError ? error : null;
  const message = e ? e.message : error instanceof Error ? error.message : String(error);
  return (
    <div class="fmsg e" role="alert">
      <span class="t">{message}</span>
      {e?.fix ? <span>{e.fix}</span> : null}
      {e && e.code !== 'studio_unreachable' ? <span class="small faint">{e.code}</span> : null}
      {cli ? <Cli cmd={cli} always /> : null}
    </div>
  );
}

// ---- dialog ------------------------------------------------------------------------

export function Dialog({ title, onClose, children, footer, wide, labelledBy }: {
  title: ComponentChildren;
  onClose: () => void;
  children: ComponentChildren;
  footer?: ComponentChildren;
  wide?: boolean;
  labelledBy?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const id = labelledBy ?? 'dlg-title';
  useEffect(() => {
    const d = ref.current;
    if (d && !d.open) d.showModal();
    return () => d?.close();
  }, []);
  return (
    <dialog ref={ref} class={`dlg${wide ? ' wide' : ''}`} aria-labelledby={id}
      onCancel={(e: TargetedEvent<HTMLDialogElement, Event>) => {
        e.preventDefault();
        onClose();
      }}>
      <div class="dlg-h">
        <h2 id={id}>{title}</h2>
        <button type="button" class="btn small ghost" onClick={onClose} aria-label="Close">Close</button>
      </div>
      <div class="dlg-b">{children}</div>
      {footer ? <div class="dlg-f">{footer}</div> : null}
    </dialog>
  );
}

// ---- sparkline ---------------------------------------------------------------------------

export function Spark({ values, width = 88, height = 22, label }: {
  values: (number | null)[];
  width?: number;
  height?: number;
  label?: string;
}) {
  const pts = values.map((v, i) => [i, v] as const).filter((p): p is readonly [number, number] =>
    p[1] !== null && Number.isFinite(p[1]));
  if (pts.length < 2) return <span class="faint small">—</span>;
  const xs = pts.map((p) => p[0]);
  const ys = pts.map((p) => p[1]);
  const x0 = Math.min(...xs);
  const x1 = Math.max(...xs);
  const y0 = Math.min(...ys);
  const y1 = Math.max(...ys);
  const sx = (x: number) => 2 + ((x - x0) / (x1 - x0 || 1)) * (width - 6);
  const sy = (y: number) => 3 + (1 - (y - y0) / (y1 - y0 || 1)) * (height - 6);
  const d = pts.map((p, i) => `${i ? 'L' : 'M'}${sx(p[0]).toFixed(1)},${sy(p[1]).toFixed(1)}`).join('');
  const last = pts[pts.length - 1]!;
  return (
    <svg class="spark" width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img"
      aria-label={label ?? `trend from ${ys[0]!.toPrecision(3)} to ${last[1].toPrecision(3)}`}>
      <path d={d} />
      <circle cx={sx(last[0])} cy={sy(last[1])} r="2.2" />
    </svg>
  );
}

// ---- toast ----------------------------------------------------------------------------------

const toastMsg = signal<{ text: string; err: boolean } | null>(null);
let toastTimer: ReturnType<typeof setTimeout> | undefined;

export function toast(text: string, err = false): void {
  toastMsg.value = { text, err };
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toastMsg.value = null;
  }, err ? 6000 : 3000);
}

export function Toast() {
  const t = toastMsg.value;
  if (!t) return null;
  return <div class={`toast${t.err ? ' err' : ''}`} role="status">{t.text}</div>;
}

export function Spinner({ label }: { label?: string }) {
  return <span class="spin" role="status" aria-label={label ?? 'Loading'} />;
}
