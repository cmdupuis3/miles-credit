// App-wide state: hosts, runs, approvals and the event stream. Views read these signals; loaders refresh them when
// events say something changed. Everything here is a reader over the studio's cache: the GUI keeps nothing of its own
// (DESIGN §2).

import { batch, computed, effect, signal } from '@preact/signals';
import { api, ApiError, setUnauthorizedHandler } from '../api/client';
import { openStream, type StreamStatus } from '../api/events';
import type {
  Approval, ConnectionStatus, Experiment as ExperimentRow, HostInfo, LocalEvent, RemoteHello, RunSnapshot,
} from '../api/types.gen';
import { joinExperiments, type Experiment } from '../lib/experiments';
import { parseTime } from '../lib/format';

export interface HostView extends ConnectionStatus {
  transport: HostInfo['transport'] | null;
  isDefault: boolean;
  hello: RemoteHello | null;
}

export const loggedOut = signal(false);
export const studioDown = signal<string | null>(null);

export const hosts = signal<HostView[]>([]);
export const hostsLoaded = signal(false);

export const runs = signal<RunSnapshot[]>([]);
export const runsLoaded = signal(false);
export const runsError = signal<ApiError | null>(null);

export const approvals = signal<Approval[]>([]);
export const streamStatus = signal<StreamStatus>('connecting');
/** ms epoch of the newest successful sync we know of. */
export const lastSync = signal<number | null>(null);
export const syncing = signal(false);
export const syncError = signal<string | null>(null);

/** A clock for "12 s ago" labels: one tick a second, shared by everything. */
export const now = signal(Date.now());

/** The studio's experiments (GET /api/experiments), reloaded with the runs and the approvals. */
const experimentRows = signal<ExperimentRow[]>([]);
export const experiments = computed(() => joinExperiments(experimentRows.value, runs.value, approvals.value));
export const pendingApprovals = computed(() => approvals.value.filter((a) => a.state === 'pending'));

/** Which run each experiment's tabs show, when the person picked one from the run menu; else its focus run. */
const picked = signal<Record<string, string>>({});

export function selectedRun(x: Experiment): RunSnapshot {
  const id = picked.value[x.key];
  return x.runs.find((r) => r.run_id === id) ?? x.focus;
}

export function pickRun(x: Experiment, runId: string): void {
  picked.value = { ...picked.value, [x.key]: runId };
}

/** Rarely-used: a request that only reads the studio's cache (never waits on HPC). */
const CACHE_ONLY = 1e9;

setUnauthorizedHandler(() => {
  loggedOut.value = true;
});

function handleLoadError(e: unknown): void {
  if (e instanceof ApiError && e.code === 'studio_unreachable') studioDown.value = e.fix ?? e.message;
}

export async function loadHosts(): Promise<void> {
  try {
    const [infos, conns] = await Promise.all([api.hosts(), api.connection()]);
    studioDown.value = null;
    const byName = new Map(infos.map((h) => [h.name, h]));
    hosts.value = conns.map((c) => ({
      ...c,
      transport: byName.get(c.host)?.transport ?? null,
      isDefault: byName.get(c.host)?.default ?? false,
      hello: (c.remote as RemoteHello | null) ?? null,
    }));
    hostsLoaded.value = true;
  } catch (e) {
    handleLoadError(e);
  }
}

let experimentsAsked = 0;

/** The studio's grouping of its cache, or null when it failed or a newer request was sent meanwhile. */
async function fetchExperiments(): Promise<ExperimentRow[] | null> {
  const n = ++experimentsAsked;
  try {
    const list = await api.experiments({ max_age_s: CACHE_ONLY });
    return n === experimentsAsked ? list : null;
  } catch (e) {
    handleLoadError(e);
    return null;
  }
}

export async function loadExperiments(): Promise<void> {
  const rows = await fetchExperiments();
  if (rows) experimentRows.value = rows;
}

/** `fresh`: allow the studio to sync stale runs first (slower); otherwise serve its cache. The experiments come right
 * after, from the cache those runs are in, and land with them. */
export async function loadRuns(fresh = false): Promise<void> {
  try {
    const list = await api.runs({ max_age_s: fresh ? 300 : CACHE_ONLY });
    const rows = await fetchExperiments();
    batch(() => {
      runs.value = list;
      if (rows) experimentRows.value = rows;
      runsLoaded.value = true;
      runsError.value = null;
      studioDown.value = null;
      const newest = Math.max(0, ...list.map((r) => parseTime(r.as_of) ?? 0));
      if (newest && (!lastSync.value || newest > lastSync.value)) lastSync.value = newest;
    });
  } catch (e) {
    handleLoadError(e);
    runsError.value = e instanceof ApiError ? e : null;
    runsLoaded.value = true;
  }
}

export async function loadApprovals(): Promise<void> {
  try {
    const [list, rows] = await Promise.all([api.approvals(), fetchExperiments()]);
    batch(() => {
      approvals.value = list;
      if (rows) experimentRows.value = rows;
    });
  } catch (e) {
    handleLoadError(e);
  }
}

/** Replace one run in the list (after a get_run, cancel or start). */
export function putRun(r: RunSnapshot): void {
  const list = runs.value;
  const i = list.findIndex((x) => x.run_id === r.run_id);
  runs.value = i < 0 ? [r, ...list] : list.map((x, j) => (j === i ? r : x));
  reloadExperiments();
}

export async function syncNow(): Promise<void> {
  if (syncing.value) return;
  syncing.value = true;
  syncError.value = null;
  try {
    const reports = await api.sync({});
    const errs = reports.flatMap((r) => r.errors.map((e) => `${r.host}: ${e}`));
    syncError.value = errs.length ? errs.join('; ') : null;
    const newest = Math.max(0, ...reports.map((r) => parseTime(r.as_of) ?? 0));
    if (newest) lastSync.value = Math.max(lastSync.value ?? 0, newest);
  } catch (e) {
    syncError.value = e instanceof Error ? e.message : String(e);
  } finally {
    syncing.value = false;
    await Promise.all([loadRuns(), loadHosts()]);
  }
}

// ---------------------------------------------------------------------------
// The app-wide event stream
// ---------------------------------------------------------------------------

const GLOBAL_TYPES = ['run.added', 'run.updated', 'sync.completed', 'connection.changed', 'approval.requested',
  'approval.decided', 'approval.finished', 'studio.show', 'studio.guide'];

type Listener = (ev: LocalEvent) => void;
const listeners = new Set<Listener>();

/** Hear app-wide events (the types above) as they arrive. */
export function onGlobalEvent(fn: Listener): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

function debounce(fn: () => void, ms: number): () => void {
  let t: ReturnType<typeof setTimeout> | undefined;
  return () => {
    clearTimeout(t);
    t = setTimeout(fn, ms);
  };
}

const reloadRuns = debounce(() => void loadRuns(), 300);
const reloadHosts = debounce(() => void loadHosts(), 300);
const reloadApprovals = debounce(() => void loadApprovals(), 150);
const reloadExperiments = debounce(() => void loadExperiments(), 300);

function onEvent(ev: LocalEvent): void {
  if (ev.type === 'run.added' || ev.type === 'run.updated') reloadRuns();
  else if (ev.type === 'sync.completed') {
    const t = parseTime((ev.data.as_of as string | undefined) ?? ev.ts);
    if (t) lastSync.value = Math.max(lastSync.value ?? 0, t);
    reloadRuns();
  } else if (ev.type === 'connection.changed') {
    reloadHosts();
    reloadRuns();
  } else if (ev.type.startsWith('approval.')) {
    reloadApprovals();
    if (ev.type === 'approval.requested') notifyApproval(ev);
  }
  for (const fn of listeners) fn(ev);
}

// ---------------------------------------------------------------------------
// Browser notifications for new approvals (opt-in, DESIGN §5.11)
// ---------------------------------------------------------------------------

export const notifyPermission = signal<NotificationPermission | 'unsupported'>(
  typeof Notification === 'undefined' ? 'unsupported' : Notification.permission);

export async function enableNotifications(): Promise<void> {
  if (typeof Notification === 'undefined') return;
  notifyPermission.value = await Notification.requestPermission();
}

function notifyApproval(ev: LocalEvent): void {
  if (notifyPermission.value !== 'granted' || document.visibilityState === 'visible') return;
  const title = typeof ev.data.title === 'string' ? ev.data.title : 'An action is waiting for your approval';
  try {
    const n = new Notification('CREDIT Studio: approval needed', { body: title, tag: String(ev.data.approval_id) });
    n.onclick = () => {
      window.focus();
      location.hash = '#approvals';
    };
  } catch {
    /* notifications can be blocked in some contexts */
  }
}

let started = false;

export function startStore(): void {
  if (started) return;
  started = true;
  void Promise.all([loadHosts(), loadRuns(true), loadApprovals()]);
  const stream = openStream({ types: GLOBAL_TYPES }, onEvent, (s) => {
    streamStatus.value = s;
  });
  // Logged out, the stream would only retry into 401s; logging in reloads the page, which opens a new one.
  effect(() => {
    if (loggedOut.value) stream.close();
  });
  setInterval(() => {
    now.value = Date.now();
  }, 1000);
  // `(2) CREDIT Studio` while approvals wait (DESIGN §5.1).
  effect(() => {
    const n = pendingApprovals.value.length;
    document.title = n ? `(${n}) CREDIT Studio` : 'CREDIT Studio';
  });
}
