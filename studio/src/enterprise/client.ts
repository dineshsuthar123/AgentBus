export interface ResourceScope {
  project: string;
  environment: string | null;
}

export interface Principal {
  tenant_id: string;
  id: string;
  role: string;
  agent_id: string | null;
  scope?: ResourceScope;
  resource_scopes?: ResourceScope[];
}

export function resourceScopes(principal: Principal): ResourceScope[] {
  if (principal.resource_scopes?.length) return principal.resource_scopes;
  return principal.scope ? [principal.scope] : [];
}

export interface BrowserCredentials {
  csrfToken: string;
}

export interface BrowserBootstrap {
  oidc_enabled: boolean;
  preview_token_allowed: boolean;
  session: { principal: Principal; csrf_token: string } | null;
}

export async function getBrowserBootstrap(signal?: AbortSignal): Promise<BrowserBootstrap> {
  const response = await fetch("/v1/browser/session", {
    signal, credentials: "same-origin", cache: "no-store", redirect: "error", referrerPolicy: "no-referrer",
  });
  if (!response.ok) throw new RequestError("Enterprise sign-in is unavailable.", response.status);
  return await response.json() as BrowserBootstrap;
}

export interface Agent {
  id: string;
  name: string;
  project: string;
  environment: string;
  framework?: string | null;
  provider?: string | null;
  owner_id?: string | null;
  capabilities: string[];
  version?: string | null;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export const policyEffects = ["ALLOW", "DENY", "REQUIRE_APPROVAL", "REQUIRE_ADDITIONAL_VERIFICATION", "DEFER"] as const;
export interface Rule {
  name: string;
  effect: typeof policyEffects[number];
  operation: string;
  resource?: string;
  resource_prefix?: string;
  project?: string;
  environment?: string;
  agent_id?: string;
  approval_stages?: { role: string; count: number }[];
}
export interface Policy {
  version: number;
  rules: Rule[];
  published_at: string;
  author_id: string;
}

export interface Action {
  id: string;
  agent_id: string;
  operation: string;
  resource: string;
  fingerprint: string;
  policy_version: number;
  decision: string;
  state: string;
  verification_state?: string | null;
  created_at: string;
  arguments?: Record<string, unknown>;
  approvals?: Record<string, unknown>[];
}

export interface AuditEvent {
  sequence: number;
  actor_id: string;
  kind: string;
  target_id: string;
  details: Record<string, unknown>;
  created_at: string;
  digest: string;
  previous_digest: string;
}

export interface Job {
  id: string;
  kind: string;
  status: string;
  priority: number;
  attempt: number;
  fence: number;
  available_at: string;
  created_at: string;
  updated_at: string;
  lease_expires_at: string | null;
  cancel_requested: boolean;
  requester_id?: string;
  workflow_run_id?: string | null;
  result: unknown;
  error_code: string | null;
  attempts?: Record<string, unknown>[];
}

export interface RuntimeCapabilities {
  hosted_execution_available: boolean;
  supported_workflows: string[];
}

interface MutationOptions {
  idempotencyKey?: string;
}

export interface Client {
  get<T>(path: string, signal?: AbortSignal): Promise<T>;
  list<T>(path: string, signal?: AbortSignal): Promise<T[]>;
  mutate<T>(path: string, method: "POST" | "PATCH" | "PUT" | "DELETE", payload: unknown, options?: MutationOptions): Promise<T>;
}

export class RequestError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

function formatError(body: unknown, status: number) {
  const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
  if (typeof detail === "string" && detail.length <= 300) return detail;
  if (Array.isArray(detail)) {
    return detail.slice(0, 4).map((entry: { loc?: unknown[]; msg?: string }) => {
      const field = Array.isArray(entry?.loc) ? entry.loc.slice(1).join(".") : "";
      return (field ? field + " — " : "") + String(entry?.msg ?? "Invalid field").slice(0, 180);
    }).join("; ");
  }
  return "Enterprise API returned HTTP " + status + ".";
}

export function createClient(credentials: string | BrowserCredentials, onUnauthenticated?: () => void): Client {
  async function request<T>(path: string, method: string, payload?: unknown, signal?: AbortSignal, options?: MutationOptions): Promise<T> {
    const queryStart = path.indexOf("?");
    const pathname = queryStart < 0 ? path : path.slice(0, queryStart);
    if (!/^\/v1\/(?:[A-Za-z0-9][A-Za-z0-9._-]*\/)*[A-Za-z0-9][A-Za-z0-9._-]*$/.test(pathname) || /[^!-~]/.test(path)) {
      throw new Error("Invalid enterprise API path.");
    }
    if (queryStart >= 0) {
      const query = path.slice(queryStart + 1);
      if (method !== "GET" || !query || query.length > 2048 || new URLSearchParams(query).toString() !== query) {
        throw new Error("Invalid enterprise API query.");
      }
    }
    const headers = new Headers({ Accept: "application/json" });
    const bearerMode = typeof credentials === "string";
    if (bearerMode) headers.set("Authorization", "Bearer " + credentials);
    else headers.set("X-Syndra-CSRF", credentials.csrfToken);
    const body = payload === undefined ? undefined : JSON.stringify(payload);
    if (body !== undefined) headers.set("Content-Type", "application/json");
    if (options?.idempotencyKey) headers.set("Idempotency-Key", options.idempotencyKey);
    const response = await fetch(path, {
      method, headers, body, signal, cache: "no-store", credentials: bearerMode ? "omit" : "same-origin",
      redirect: "error", referrerPolicy: "no-referrer",
    });
    if (response.status === 401 && !signal?.aborted) onUnauthenticated?.();
    const data: unknown = response.headers.get("content-type")?.includes("application/json") ? await response.json() : null;
    if (!response.ok) throw new RequestError(formatError(data, response.status), response.status);
    if (response.status === 204) return undefined as T;
    if (data === null) throw new Error("Enterprise API did not return JSON.");
    return data as T;
  }
  return {
    get: (path, signal) => request(path, "GET", undefined, signal),
    async list<T>(path: string, signal?: AbortSignal) {
      const data = await request<{ items: T[] }>(path, "GET", undefined, signal);
      if (!Array.isArray(data.items)) throw new Error("Enterprise API did not return a record list.");
      return data.items;
    },
    mutate: (path, method, payload, options) => request(path, method, payload, undefined, options),
  };
}

export function describeError(error: unknown) {
  return error instanceof TypeError
    ? "The enterprise API is unreachable. Check the service connection and retry."
    : error instanceof Error ? error.message : "The request failed.";
}

export function requestPath(resource: string, id: string, suffix = "") {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/.test(id)) throw new Error("Invalid record identifier.");
  return "/v1/" + resource + "/" + id + suffix;
}

export function asObject(value: string, label: string): Record<string, unknown> {
  const parsed: unknown = JSON.parse(value);
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new Error(label + " must be a JSON object.");
  }
  return parsed as Record<string, unknown>;
}

export function titleCase(value: string) {
  return value.replace(/[_-]+/g, " ").toLowerCase().replace(/^./, (char) => char.toUpperCase());
}

export function dateLabel(value?: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium", timeStyle: "short",
  }).format(date);
}
