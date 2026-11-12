// The typed JSON client for credit-studio's /api (credit_mcp/faces/http_app.py). Same origin, session cookie only:
// the page never sees the bearer token, and never puts a session or token in a URL (DESIGN §6).

import type {
  ActivityPage, ApiErrorBody, Approval, LoginStep, RemoteFile, ActivityRequest, FocusRequest, GuidePopRequest, GuideState,
  CancelRequest, CancelResult, CheckRequest, ConvertRequest, CopyTemplateRequest, CheckResult, ConfigText, ConnectionStatus, DecideRequest, Diagnosis,
  EditRequest, EditResult, EventPage, Experiment, HostInfo, Listing, Logs, Metrics, Outputs, Plan, PlanRequest, ResumeRequest,
  RunSnapshot, StartRequest, SyncReport, SyncRequest,
} from './types.gen';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly fix: string | null;
  readonly data: Record<string, unknown>;

  constructor(status: number, body: ApiErrorBody) {
    super(body.message);
    this.name = 'ApiError';
    this.status = status;
    this.code = body.code;
    this.fix = body.fix ?? null;
    this.data = body.data ?? {};
  }
}

/** Called on any 401: the session ended (studio restarted, cookie expired) or never began. */
let onUnauthorized: () => void = () => {};
export function setUnauthorizedHandler(fn: () => void): void {
  onUnauthorized = fn;
}

type Query = Record<string, string | number | boolean | string[] | null | undefined>;

export function withQuery(path: string, q?: Query): string {
  if (!q) return path;
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) {
    if (v === undefined || v === null) continue;
    params.set(k, Array.isArray(v) ? v.join(',') : String(v));
  }
  const s = params.toString();
  return s ? `${path}?${s}` : path;
}

async function request<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  let r: Response;
  try {
    r = await fetch(path, {
      method,
      credentials: 'same-origin',
      headers: body === undefined ? { Accept: 'application/json' } :
        { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e;
    throw new ApiError(0, { code: 'studio_unreachable', message: 'CREDIT Studio is not answering.',
      fix: 'Is credit-studio still running? Start it again, then open the link it prints.' });
  }
  let data: unknown = null;
  const text = await r.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }
  if (r.status === 401) onUnauthorized();
  if (!r.ok) {
    const err = (data as { error?: ApiErrorBody } | null)?.error;
    throw new ApiError(r.status, err ?? { code: `http_${r.status}`, message: text.slice(0, 300) || `HTTP ${r.status}` });
  }
  return data as T;
}

const get = <T>(path: string, q?: Query, signal?: AbortSignal) => request<T>('GET', withQuery(path, q), undefined, signal);
const post = <T>(path: string, body: unknown = {}) => request<T>('POST', path, body);
const put = <T>(path: string, body: unknown = {}) => request<T>('PUT', path, body);
const enc = encodeURIComponent;

export interface MetricsQuery {
  source: 'epoch' | 'progress';
  columns?: string[];
  buckets?: number;
  t0?: string;
  t1?: string;
  max_age_s?: number;
}

export const api = {
  hosts: () => get<HostInfo[]>('/api/hosts'),
  connection: () => get<ConnectionStatus[]>('/api/connection'),
  sync: (body: SyncRequest = {}) => post<SyncReport[]>('/api/sync', body),

  runs: (q: { host?: string; states?: string[]; max_age_s?: number } = {}) => get<RunSnapshot[]>('/api/runs', q),
  experiments: (q: { host?: string; max_age_s?: number } = {}) => get<Experiment[]>('/api/experiments', q),
  metrics: (id: string, q: MetricsQuery, signal?: AbortSignal) =>
    get<Metrics>(`/api/runs/${enc(id)}/metrics`, { ...q }, signal),
  runEvents: (id: string, q: { after?: number; types?: string[]; limit?: number } = {}) =>
    get<EventPage>(`/api/runs/${enc(id)}/events`, q),
  logs: (id: string, q: { job_key?: string; tail_bytes?: number; grep?: string } = {}, signal?: AbortSignal) =>
    get<Logs>(`/api/runs/${enc(id)}/logs`, q, signal),
  outputs: (id: string, max_age_s?: number) => get<Outputs>(`/api/runs/${enc(id)}/outputs`, { max_age_s }),
  diagnosis: (id: string) => get<Diagnosis>(`/api/runs/${enc(id)}/diagnosis`),
  cancel: (id: string, body: CancelRequest) => post<CancelResult>(`/api/runs/${enc(id)}/cancel`, body),
  resume: (id: string, body: ResumeRequest = {}) => post<Plan>(`/api/runs/${enc(id)}/resume`, body),

  plan: (body: PlanRequest) => post<Plan>('/api/plans', body),
  /** `confirm_gpu_hours`: typed by the person, for a plan over the per-plan budget. */
  start: (planId: string, body: StartRequest = {}) => post<RunSnapshot>(`/api/plans/${enc(planId)}/start`, body),

  readConfig: (path: string, host?: string) => get<ConfigText>('/api/configs', { path, host }),
  checkConfig: (body: CheckRequest) => post<CheckResult>('/api/configs/check', body),
  editConfig: (body: EditRequest) => post<EditResult>('/api/configs/edit', body),
  convertConfig: (body: ConvertRequest) => post<EditResult>('/api/configs/convert', body),
  examples: (host?: string) => get<string[]>('/api/examples', { host }),
  copyTemplate: (body: CopyTemplateRequest) => post<EditResult>('/api/configs/copy-template', body),

  files: (path: string, pattern?: string, host?: string) => get<Listing>('/api/files', { path, pattern, host }),
  file: (path: string, q: { offset?: number; length?: number; host?: string } = {}) =>
    get<RemoteFile>('/api/file', { path, ...q }),

  login: (host: string) => post<LoginStep>(`/api/hosts/${enc(host)}/login`),
  loginContinue: (host: string, loginId: string, body: { responses?: string[]; trust_host_key?: boolean }) =>
    post<LoginStep>(`/api/hosts/${enc(host)}/login/${enc(loginId)}`, body),
  logout: (host: string) => post<{ ok: boolean }>(`/api/hosts/${enc(host)}/logout`),
  /** No session needed: whether this browser is logged in, and the hosts whose login also logs it in. */
  session: () => get<{ logged_in: boolean; hosts: string[] }>('/api/session'),
  /** Logging this browser in with a host's own login (password + Duo); the last step sets the session cookie. */
  sessionLogin: (host: string) => post<LoginStep>(`/api/session/${enc(host)}/login`),
  sessionLoginContinue: (host: string, loginId: string, body: { responses?: string[] }) =>
    post<LoginStep>(`/api/session/${enc(host)}/login/${enc(loginId)}`, body),

  /** The activity log both the person and Claude write (DESIGN §5.10), newest first. */
  activity: (q: { limit?: number; before?: number } = {}) => get<ActivityPage>('/api/activity', q),
  /** Log something only the GUI knows (a view, a draft); the studio sets the actor from the session. */
  reportActivity: (body: ActivityRequest) => post<{ id: number | null }>('/api/activity', body),
  /** Claude's guide: the stack of things to click (DESIGN §5.10). */
  guide: () => get<GuideState>('/api/studio/guide'),
  guidePop: (body: GuidePopRequest) => post<GuideState>('/api/studio/guide/pop', body),
  guideClear: () => request<GuideState>('DELETE', '/api/studio/guide'),
  /** What this tab shows, for Claude's get_studio_context. */
  focus: (body: FocusRequest) => put<{ ok: boolean }>('/api/studio/focus', body),

  approvals: (states?: string[]) => get<Approval[]>('/api/approvals', { states }),
  decide: (id: string, decision: 'approve' | 'reject', body: DecideRequest = {}) =>
    post<Approval>(`/api/approvals/${enc(id)}/${decision}`, body),
};

/** A short message for any thrown value. */
export function errorText(e: unknown): string {
  if (e instanceof ApiError) return e.message;
  if (e instanceof Error) return e.message;
  return String(e);
}
