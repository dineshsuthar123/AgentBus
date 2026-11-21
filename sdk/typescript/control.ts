import { readDocument, validateEndpoint } from "./gateway.ts";

type ObjectValue = Record<string, unknown>;

export interface AgentRegistration {
  name: string;
  capabilities: string[];
  project?: string;
  environment?: string;
  framework?: string;
  provider?: string;
  version?: string;
}

export interface RegisteredAgent extends AgentRegistration {
  id: string;
  project: string;
  environment: string;
  version: string;
}

export interface AgentCredential {
  id: string;
  token: string;
  expires_at: string;
}

export interface ActionInput {
  agent_id: string;
  operation: string;
  resource: string;
  arguments: ObjectValue;
  idempotency_key: string;
}

export class ControlPlaneError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown) {
    super(typeof detail === "string" ? detail : "Syndra rejected the request");
    this.name = "ControlPlaneError";
    this.status = status;
    this.detail = detail;
  }
}

export class ControlPlaneClient {
  readonly #base: string;
  readonly #bearer: string;
  readonly #organization?: string;

  readonly #traceparent?: () => string | undefined;

  constructor(baseUrl: string, bearer: string, organization?: string, traceparent?: () => string | undefined) {
    this.#base = validateEndpoint(baseUrl).toString().replace(/\/+$/, "");
    this.#bearer = bearer;
    this.#organization = organization;
    this.#traceparent = traceparent;
  }

  registerAgent(registration: AgentRegistration): Promise<RegisteredAgent> {
    return this.#request("POST", "/v1/agents", { ...registration });
  }

  issueAgentCredential(agentId: string, ttlSeconds = 3600): Promise<AgentCredential> {
    return this.#request("POST", `/v1/agents/${encodeURIComponent(agentId)}/credentials`, {
      ttl_seconds: ttlSeconds,
    });
  }

  evaluate(action: ActionInput): Promise<ObjectValue> {
    return this.#request("POST", "/v1/actions/evaluate", { ...action });
  }

  submit(action: ActionInput): Promise<ObjectValue> {
    return this.#request("POST", "/v1/actions/submit", { ...action });
  }

  inspect(actionId: string): Promise<ObjectValue> {
    return this.#request("GET", this.#actionPath(actionId));
  }

  decide(actionId: string, decision: "approve" | "reject", reason?: string): Promise<ObjectValue> {
    return this.#request("POST", this.#actionPath(actionId) + "/approvals", { decision, reason });
  }

  execute(actionId: string): Promise<ObjectValue> {
    return this.#request("POST", this.#actionPath(actionId) + "/execute");
  }

  readCounter(counterId: string): Promise<ObjectValue> {
    return this.#request("GET", `/v1/counters/${encodeURIComponent(counterId)}`);
  }

  receipt(actionId: string): Promise<ObjectValue> {
    return this.#request("GET", this.#actionPath(actionId) + "/receipt");
  }

  #actionPath(actionId: string): string {
    return `/v1/actions/${encodeURIComponent(actionId)}`;
  }

  async #request<T>(method: "GET" | "POST", path: string, payload?: ObjectValue): Promise<T> {
    const headers = new Headers({ Authorization: `Bearer ${this.#bearer}`, Accept: "application/json" });
    if (payload !== undefined) headers.set("Content-Type", "application/json");
    const traceparent = this.#traceparent?.();
    if (traceparent) headers.set("traceparent", traceparent);
    if (this.#organization) headers.set("X-Syndra-Organization", this.#organization);
    const response = await fetch(this.#base + path, {
      method,
      headers,
      body: payload === undefined ? undefined : JSON.stringify(payload),
      redirect: "error",
      credentials: "omit",
      signal: AbortSignal.timeout(45_000),
    });
    let body: unknown;
    try {
      body = await readDocument(response);
    } catch {
      throw new ControlPlaneError(response.status, "Malformed or oversized control-plane response");
    }
    if (body === null || typeof body !== "object" || Array.isArray(body)) {
      throw new ControlPlaneError(response.status, "Malformed control-plane response");
    }
    if (!response.ok) throw new ControlPlaneError(response.status, (body as ObjectValue).detail);
    return body as T;
  }
}
