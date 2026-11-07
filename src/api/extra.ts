// Shapes the studio returns as plain dicts (not credit_mcp.models), written down from service.py and CONTRACTS A7.
// Keep them in step by hand; `types.gen.ts` covers everything that has a Pydantic model.

import type { Float, Plan } from './types.gen';

/** CONTRACTS A7.2: one step of the in-process SSH login, relayed to the Connect dialog. */
export interface LoginStep {
  login_id: string | null;
  state: 'prompt' | 'confirm_host_key' | 'connected' | 'failed';
  prompts?: { prompt: string; echo: boolean }[];
  instructions?: string | null;
  host_key?: { fingerprint: string; type: string } | null;
  error?: string | null;
}

export interface ApiErrorBody {
  code: string;
  message: string;
  fix?: string | null;
  data?: Record<string, unknown>;
}

/** What the person sees on an approval card: built by the studio from the plan, files and run (service.py). */
export interface ApprovalSummary {
  title?: string;
  /** start_run */
  plan?: Plan;
  gpu_hours?: Float | null;
  budgets?: { max_gpu_hours_per_plan?: number | null; max_gpu_hours_per_day?: number | null } | null;
  /** edit_config, create_config */
  diff?: string;
  /** cancel_run: the run's live jobs when the card was built */
  run_id?: string;
  jobs?: string[];
  scope?: string;
  /** adopt_run */
  args?: Record<string, unknown>;
}

export type ApprovalState = 'pending' | 'running' | 'done' | 'failed' | 'rejected' | 'expired';

export interface Approval {
  approval_id: string;
  action: 'start_run' | 'cancel_run' | 'adopt_run' | 'edit_config' | 'create_config' | 'copy_template' |
    'convert_config';
  host: string;
  args: Record<string, unknown>;
  summary: ApprovalSummary;
  state: ApprovalState;
  requested_by: string | null;
  /** Unix seconds */
  created_at: number;
  expires_at: number;
  decided_at: number | null;
  decided_by: string | null;
  result: unknown;
  error: ApiErrorBody | null;
  approve_url?: string | null;
}

/** The remote `read` result (GET /api/file). */
export interface RemoteFile {
  path: string;
  size: number;
  mtime: number;
  sha256: string;
  offset: number;
  data: string;
  encoding: 'utf-8' | 'base64';
  eof: boolean;
}

/** `hello.policy` (miles-credit credit/remote/__init__.py). */
export interface HostPolicy {
  configured?: boolean;
  files?: unknown;
  budgets?: { max_gpu_hours_per_plan?: number | null; max_gpu_hours_per_day?: number | null };
  budget_errors?: unknown[];
  used_gpu_hours_24h?: number | null;
  setup_command?: string;
}

/** The parts of the remote `hello` result the GUI reads. */
export interface Hello {
  credit_version?: string;
  python?: string;
  host?: string;
  user?: string;
  system?: string;
  allowed_roots?: string[];
  policy?: HostPolicy;
}
