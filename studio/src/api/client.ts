import type {
    ApprovalDecisionResponse,
    ApprovalListResponse,
    AttemptListResponse,
  ChangeListResponse,
  DiffResponse,
  DoctorResponse,
  FileContentResponse,
  InfoResponse,
  ProviderListResponse,
  ProvenanceResponse,
  ReplayAcceptedResponse,
  ReplayCreateRequest,
  ReplayListResponse,
  ReplaySessionResponse,
  RunAcceptedResponse,
  RunCreateRequest,
  RunListResponse,
  RunReplayabilityResponse,
  RunReportResponse,
  RunSummary,
  SchedulerResponse,
  TaskListResponse,
  ToolAuditListResponse,
  ToolInvocationListResponse,
    TraceResponse,
    TraceSpanListResponse,
    TraceVerificationResponse,
  UsageResponse,
  WorkspaceValidationResponse,
  WorktreeListResponse
} from "./types";

export interface ControlErrorBody {
  error?: { code?: string; message?: string; retryable?: boolean };
}

export class StudioApiError extends Error {
  public constructor(
    public readonly code: string,
    message: string,
    public readonly status: number,
    public readonly retryable = false
  ) {
    super(message);
    this.name = "StudioApiError";
  }
}

export type FetchLike = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

export type OnboardingState = "offer" | "unavailable" | "skipped" | "queued" | "accepted" | "sent" | "unconfirmed" | "expired";
type OnboardingAction = { action: "visit" | "retry" | "skip" } | { action: "share"; contact: { name: string; email: string } };

export interface ReadRequestOptions {
  force?: boolean;
  signal?: AbortSignal;
  staleTimeMilliseconds?: number;
  timeoutMilliseconds?: number;
}

interface CachedRead {
  storedAt: number;
  value: unknown;
  size: number;
}

interface InflightRead {
  consumers: Set<symbol>;
  controller: AbortController;
  promise: Promise<unknown>;
  settled: boolean;
  generation: number;
}

const MAX_CACHED_READS = 128;
const MAX_CACHE_BYTES = 4 * 1024 * 1024;
const MAX_CACHED_RESPONSE_BYTES = 512 * 1024;

export class StudioClient {
  private readonly origin: URL;
  private readonly fetcher: FetchLike;
  private readonly cache = new Map<string, CachedRead>();
  private readonly inflight = new Map<string, InflightRead>();
  private cacheHits = 0;
  private deduplicatedReads = 0;
  private cacheBytes = 0;
  private generation = 0;
  private disposed = false;
  private readonly activeRequests = new Set<AbortController>();

  public constructor(
    private token: string,
    origin = window.location.origin,
    fetcher?: FetchLike
  ) {
    if (token && token.trim().length < 32) {
      throw new Error("The Syndra session token must contain at least 32 characters.");
    }
    this.origin = validateStudioOrigin(origin);
    this.fetcher = fetcher ?? bindBrowserFetch();
  }

  public info(options?: ReadRequestOptions) { return this.read<InfoResponse>("/api/v1/info", options); }
  public onboarding(action: OnboardingAction, signal?: AbortSignal) {
    return this.fetchJson<{ state: OnboardingState }>("POST", "/api/v1/studio/onboarding", action, signal, 12_000);
  }
  public providers(options?: ReadRequestOptions) { return this.read<ProviderListResponse>("/api/v1/providers", options); }
  public checkProvider(provider: string) {
    return this.request<import("./types").ProviderSummary>("POST", "/api/v1/providers/check", { provider, live_consent: true });
  }
  public createDemoWorkspace(profile: "python-calculator" | "payment-safety") {
    return this.request<import("./types").DemoWorkspaceResponse>("POST", "/api/v1/studio/demo-workspaces", { profile });
  }
  public repairCases(offset = 0, options?: ReadRequestOptions) { return this.read<import("./types").RepairCaseListResponse>(`/api/v1/customer-repair/cases?limit=50&offset=${offset}`, options); }
  public repairConnections(options?: ReadRequestOptions) { return this.read<import("./types").RepairConnectionsResponse>("/api/v1/customer-repair/connections", options); }
  public checkRepairConnection(id: string) { return this.request<import("./types").RepairConnectionResponse>("POST", `/api/v1/customer-repair/connections/${segment(id)}/check`); }
  public connectedPreview(caseId: string, offset = 0, options?: ReadRequestOptions) { return this.read<import("./types").ConnectedPreviewResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}/connected-preview?offset=${offset}`, options); }
  public refreshConnectedRepair(caseId: string, request: import("./types").ConnectedRefreshRequest) { return this.request<import("./types").ConnectedPreviewResponse>("POST", `/api/v1/customer-repair/cases/${segment(caseId)}/connected-preview`, request); }
  public createConnectedPlan(caseId: string, request: import("./types").ConnectedPlanRequest) { return this.request<import("./types").ConnectedPlanResponse>("POST", `/api/v1/customer-repair/cases/${segment(caseId)}/plans`, request); }
  public connectedPlans(caseId: string, options?: ReadRequestOptions) { return this.read<import("./types").ConnectedPlansResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}/plans`, options); }
  public connectedPlan(id: string, options?: ReadRequestOptions) { return this.read<import("./types").ConnectedPlanResponse>(`/api/v1/customer-repair/plans/${segment(id)}`, options); }
  public approveConnectedPlan(id: string, digest: string) { return this.request<import("./types").ConnectedPlanResponse>("POST", `/api/v1/customer-repair/plans/${segment(id)}/approve`, { plan_digest: digest }); }
  public executeConnectedPlan(id: string, retryUnknown = false) { return this.request<import("./types").ConnectedPlanResponse>("POST", `/api/v1/customer-repair/plans/${segment(id)}/execute`, { retry_unknown: retryUnknown }); }
  public stopConnectedPlan(id: string) { return this.request<import("./types").ConnectedPlanResponse>("POST", `/api/v1/customer-repair/plans/${segment(id)}/stop`); }
  public reconcileConnectedPlan(id: string) { return this.request<import("./types").ConnectedPlanResponse>("POST", `/api/v1/customer-repair/plans/${segment(id)}/reconcile`); }
  public pauseConnectedPlan(id: string, resume = false) { return this.request<import("./types").ConnectedPlanResponse>("POST", `/api/v1/customer-repair/plans/${segment(id)}/${resume ? "continue" : "pause"}`); }
  public repairCase(caseId: string, options?: ReadRequestOptions) { return this.read<import("./types").RepairCaseResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}`, options); }
  public createRepairDemo() { return this.request<import("./types").RepairCaseResponse>("POST", "/api/v1/customer-repair/demo"); }
  public repairTemplate(options?: ReadRequestOptions) { return this.read<import("./types").RepairImportRequest>("/api/v1/customer-repair/template", options); }
  public importRepair(snapshot: unknown) { return this.request<import("./types").RepairCaseResponse>("POST", "/api/v1/customer-repair/cases", { snapshot }); }
  public currentRepairPreview(caseId: string, options?: ReadRequestOptions) { return this.read<import("./types").RepairPreviewResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}/preview`, options); }
  public previewRepair(caseId: string) { return this.request<import("./types").RepairPreviewResponse>("POST", `/api/v1/customer-repair/cases/${segment(caseId)}/preview`); }
  public applyRepair(caseId: string, body: import("./types").RepairApplyRequest) { return this.request<import("./types").RepairBatchResponse>("POST", `/api/v1/customer-repair/cases/${segment(caseId)}/apply`, body); }
  public repairBatch(caseId: string, requestId: string, options?: ReadRequestOptions) { return this.read<import("./types").RepairBatchResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}/batches/${segment(requestId)}`, options); }
  public repairBatches(caseId: string, options?: ReadRequestOptions) { return this.read<import("./types").RepairBatchListResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}/batches`, options); }
  public repairEvents(caseId: string, options?: ReadRequestOptions) { return this.read<import("./types").RepairEventListResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}/events`, options); }
  public exportRepair(caseId: string, previewId: string) { return this.request<import("./types").RepairPackageResponse>("POST", `/api/v1/customer-repair/cases/${segment(caseId)}/export`, { preview_id: previewId }); }
  public repairDemoChange(caseId: string, action: "support_corrects_five" | "refund_one") { return this.request<import("./types").RepairDemoChangeResponse>("POST", `/api/v1/customer-repair/cases/${segment(caseId)}/demo-change`, { action }); }
  public repairAccount(caseId: string, purchaseId: string, options?: ReadRequestOptions) { return this.read<import("./types").RepairAccountResponse>(`/api/v1/customer-repair/cases/${segment(caseId)}/demo-account/${segment(purchaseId)}`, options); }
  public tools(options?: ReadRequestOptions) { return this.read<import("./types").ToolListResponse>("/api/v1/tools", options); }
  public policy(options?: ReadRequestOptions) { return this.read<import("./types").ToolPolicyResponse>("/api/v1/policy", options); }
  public mcpServers(options?: ReadRequestOptions) { return this.read<import("./types").McpServerListResponse>("/api/v1/mcp/servers", options); }
  public checkMcp(serverId: string) { return this.request<import("./types").McpServerCheckResponse>("POST", `/api/v1/mcp/servers/${segment(serverId)}/check`); }
  public attachIndex(workspace: string) { return this.request<import("./types").WorkspaceIndexStatusResponse>("POST", "/api/v1/workspaces/index/attach", { workspace }); }
  public buildIndex(workspace: string) { return this.request<import("./types").WorkspaceIndexMutationResponse>("POST", "/api/v1/workspaces/index", { workspace, workspace_trusted: true }); }
  public indexStatus(workspaceId: string, options?: ReadRequestOptions) { return this.read<import("./types").WorkspaceIndexStatusResponse>(`/api/v1/workspaces/${segment(workspaceId)}/index`, options); }
  public indexAction(workspaceId: string, action: "update" | "repair") { return this.request<import("./types").WorkspaceIndexMutationResponse>("POST", `/api/v1/workspaces/${segment(workspaceId)}/index/${action}`, { workspace_trusted: true }); }
  public verifyIndex(workspaceId: string) { return this.request<import("./types").WorkspaceIndexVerificationResponse>("POST", `/api/v1/workspaces/${segment(workspaceId)}/index/verify`); }
  public cancelIndex(workspaceId: string) { return this.request<import("./types").WorkspaceIndexCancellationResponse>("POST", `/api/v1/workspaces/${segment(workspaceId)}/index/cancel`); }
  public searchIndex(workspaceId: string, query: string, offset = 0) { return this.request<import("./types").WorkspaceSearchResponse>("POST", `/api/v1/workspaces/${segment(workspaceId)}/search`, { query, offset, limit: 25 }); }
  public symbol(workspaceId: string, symbolId: string, options?: ReadRequestOptions) { return this.read<import("./types").WorkspaceSymbolResponse>(`/api/v1/workspaces/${segment(workspaceId)}/symbols/${segment(symbolId)}`, options); }
  public dependencies(workspaceId: string, symbolId: string, options?: ReadRequestOptions) { return this.read<import("./types").WorkspaceGraphResponse>(`/api/v1/workspaces/${segment(workspaceId)}/dependencies/${segment(symbolId)}?depth=1&limit=50`, options); }
  public impact(workspaceId: string, subjects: string[]) { return this.request<import("./types").WorkspaceImpactResponse>("POST", `/api/v1/workspaces/${segment(workspaceId)}/impact`, { subjects, max_depth: 3, max_nodes: 100 }); }
  public contextPlan(workspaceId: string, task: string) { return this.request<import("./types").WorkspaceContextPlanResponse>("POST", `/api/v1/workspaces/${segment(workspaceId)}/context-plan`, { task, byte_budget: 32768, token_budget: 8192 }); }
  public doctor(workspace?: string, options?: ReadRequestOptions) {
    const query = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
    return this.read<DoctorResponse>(`/api/v1/doctor${query}`, options);
  }
  public runs(limit = 100, options?: ReadRequestOptions) { return this.read<RunListResponse>(`/api/v1/runs?limit=${limit}`, options); }
  public history(search: string, status: string, cursor?: string, options?: ReadRequestOptions) {
    const query = new URLSearchParams({ history: "true", limit: "50", search });
    if (status !== "all") query.set("status", status);
    if (cursor) query.set("cursor", cursor);
    return this.read<RunListResponse>(`/api/v1/runs?${query}`, options);
  }
  public run(runId: string, options?: ReadRequestOptions) { return this.read<RunSummary>(`/api/v1/runs/${segment(runId)}`, options); }
  public tasks(runId: string, options?: ReadRequestOptions) { return this.read<TaskListResponse>(`/api/v1/runs/${segment(runId)}/tasks`, options); }
  public attempts(runId: string, options?: ReadRequestOptions) { return this.read<AttemptListResponse>(`/api/v1/runs/${segment(runId)}/attempts?limit=500`, options); }
  public approvals(runId: string, options?: ReadRequestOptions) { return this.read<ApprovalListResponse>(`/api/v1/runs/${segment(runId)}/approvals`, options); }
  public report(runId: string, options?: ReadRequestOptions) { return this.read<RunReportResponse>(`/api/v1/runs/${segment(runId)}/report`, options); }
  public changes(runId: string, options?: ReadRequestOptions) { return this.read<ChangeListResponse>(`/api/v1/runs/${segment(runId)}/changes`, options); }
  public diff(runId: string, path?: string, options?: ReadRequestOptions) {
    const query = path ? `?path=${encodeURIComponent(path)}` : "";
    return this.read<DiffResponse>(`/api/v1/runs/${segment(runId)}/diff${query}`, options);
  }
  public file(runId: string, path: string, revision: "before" | "after", options?: ReadRequestOptions) {
    const safePath = path.split(/[\\/]/).filter(Boolean).map(segment).join("/");
    if (!safePath) throw new Error("Unsafe Syndra path.");
    return this.read<FileContentResponse>(
      `/api/v1/runs/${segment(runId)}/changes/${safePath}?revision=${revision}`,
      options
    );
  }
  public invocations(runId: string, options?: ReadRequestOptions) {
    return this.read<ToolInvocationListResponse>(`/api/v1/runs/${segment(runId)}/tool-invocations?limit=500`, options);
  }
  public audit(runId: string, options?: ReadRequestOptions) {
    return this.read<ToolAuditListResponse>(`/api/v1/runs/${segment(runId)}/tool-audit?limit=500`, options);
  }
  public trace(runId: string, options?: ReadRequestOptions) { return this.read<TraceResponse>(`/api/v1/runs/${segment(runId)}/trace`, options); }
  public verifyTrace(runId: string) { return this.request<TraceVerificationResponse>("POST", `/api/v1/runs/${segment(runId)}/trace/verify`); }
  public traceSpans(runId: string, options?: ReadRequestOptions) {
    return this.read<TraceSpanListResponse>(`/api/v1/runs/${segment(runId)}/trace/spans?limit=500`, options);
  }
  public provenance(runId: string, options?: ReadRequestOptions) { return this.read<ProvenanceResponse>(`/api/v1/runs/${segment(runId)}/provenance`, options); }
  public replayability(runId: string, options?: ReadRequestOptions) {
    return this.read<RunReplayabilityResponse>(`/api/v1/runs/${segment(runId)}/replayability?limit=500`, options);
  }
  public replays(traceId?: string, options?: ReadRequestOptions) {
    const query = new URLSearchParams({ limit: "500" });
    if (traceId) query.set("source_trace_id", traceId);
    return this.read<ReplayListResponse>(`/api/v1/replays?${query.toString()}`, options);
  }
  public replay(replayId: string, options?: ReadRequestOptions) { return this.read<ReplaySessionResponse>(`/api/v1/replays/${segment(replayId)}`, options); }
  public scheduler(runId: string, options?: ReadRequestOptions) { return this.read<SchedulerResponse>(`/api/v1/runs/${segment(runId)}/scheduler`, options); }
  public usage(runId: string, options?: ReadRequestOptions) { return this.read<UsageResponse>(`/api/v1/runs/${segment(runId)}/usage`, options); }
  public worktrees(runId: string, options?: ReadRequestOptions) { return this.read<WorktreeListResponse>(`/api/v1/runs/${segment(runId)}/worktrees`, options); }

  public validateWorkspace(workspace: string) {
    return this.request<WorkspaceValidationResponse>("POST", "/api/v1/workspaces/validate", {
      workspace,
      require_git: true
    });
  }

  public createRun(body: RunCreateRequest) {
    return this.request<RunAcceptedResponse>("POST", "/api/v1/runs", body);
  }

  public decideApproval(runId: string, approvalId: string, revision: number, decision: "approve" | "reject", reason?: string) {
    return this.request<ApprovalDecisionResponse>(
      "POST",
      `/api/v1/runs/${segment(runId)}/approvals/${segment(approvalId)}/${decision}`,
      { revision, reason: reason?.trim() || undefined }
    );
  }

  public createReplay(runId: string, body: ReplayCreateRequest = { mode: "offline" }) {
    return this.request<ReplayAcceptedResponse>("POST", `/api/v1/runs/${segment(runId)}/replays`, body);
  }

  public cancelReplay(replayId: string) {
    return this.request<import("./types").ReplayCancelResponse>("POST", `/api/v1/replays/${segment(replayId)}/cancel`);
  }
  public exportTrace(traceId: string) { return this.read<import("./types").TraceArchiveExportResponse>(`/api/v1/traces/${segment(traceId)}/export?include_source_content=false`, { force: true }); }
  public importTrace(archiveBase64: string) { return this.request<import("./types").TraceArchiveImportResponse>("POST", "/api/v1/traces/import", { archive_base64: archiveBase64, allow_source_content: false }); }
  public captureFixture(runId: string) { return this.request<import("./types").RegressionFixtureCaptureResponse>("POST", `/api/v1/runs/${segment(runId)}/fixtures`, { include_source_content: false }); }
  public compare(left: string, right: string) { return this.request<import("./types").ComparisonResponse>("POST", "/api/v1/comparisons?limit=100", { left, right }); }
  public comparison(comparisonId: string, after: number) { return this.read<import("./types").ComparisonResponse>(`/api/v1/comparisons/${segment(comparisonId)}?after=${after}&limit=100`); }

  public resume(runId: string) {
    return this.request<{ run_id: string; status: string; resumed: boolean }>("POST", `/api/v1/runs/${segment(runId)}/resume`);
  }

  public cancel(runId: string, reason: string) {
    return this.request<{ run_id: string; status: string; cancellation_requested: boolean }>(
      "POST",
      `/api/v1/runs/${segment(runId)}/cancel`,
      { reason }
    );
  }

  public eventsUrl(runId?: string, cursor = 0): URL {
    const path = runId ? `/api/v1/runs/${segment(runId)}/events` : "/api/v1/events";
    const url = new URL(path, this.origin);
    if (cursor > 0) url.searchParams.set("after", String(cursor));
    return url;
  }

  public authorizationHeader(): string { return this.token ? `Bearer ${this.token}` : ""; }
  public async logout() {
    this.dispose();
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 5_000);
    try {
      const response = await this.fetcher(new URL("/studio/session/logout", this.origin), {
        method: "POST", credentials: "same-origin", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw new StudioApiError("logout_unconfirmed", "Session revocation was not confirmed by the local runtime.", response.status);
    } finally {
      window.clearTimeout(timer);
    }
  }

  public dispose(): void {
    this.disposed = true;
    this.token = "";
    this.generation += 1;
    for (const entry of this.inflight.values()) entry.controller.abort();
    for (const controller of this.activeRequests) controller.abort();
    this.inflight.clear();
    this.cache.clear();
    this.cacheBytes = 0;
  }

  public queryCacheSummary(): {
    cachedReads: number;
    cacheHits: number;
    deduplicatedReads: number;
    inflightReads: number;
    cachedBytes: number;
  } {
    return {
      cachedReads: this.cache.size,
      cacheHits: this.cacheHits,
      deduplicatedReads: this.deduplicatedReads,
      inflightReads: this.inflight.size,
      cachedBytes: this.cacheBytes
    };
  }

  public invalidate(pathPrefix = "/api/v1/"): void {
    this.generation += 1;
    for (const key of this.cache.keys()) {
      if (key.startsWith(pathPrefix)) this.evict(key);
    }
  }

  private evict(path: string): void {
    this.cacheBytes -= this.cache.get(path)?.size ?? 0;
    this.cache.delete(path);
  }

  private cacheRead(path: string, value: unknown): void {
    const size = (JSON.stringify(value) ?? "").length * 2;
    if (size > MAX_CACHED_RESPONSE_BYTES) return;
    this.evict(path);
    while (this.cache.size >= MAX_CACHED_READS || this.cacheBytes + size > MAX_CACHE_BYTES) {
      const oldest = this.cache.keys().next().value;
      if (oldest === undefined) break;
      this.evict(oldest);
    }
    this.cache.set(path, { storedAt: Date.now(), value, size });
    this.cacheBytes += size;
  }

  private read<T>(path: string, options: ReadRequestOptions = {}): Promise<T> {
    if (this.disposed) return Promise.reject(sessionClosedError());
    if (options.signal?.aborted) return Promise.reject(abortError());
    const staleTime = Math.max(0, options.staleTimeMilliseconds ?? 500);
    const cached = this.cache.get(path);
    if (!options.force && cached && Date.now() - cached.storedAt <= staleTime) {
      this.cacheHits += 1;
      this.cache.delete(path);
      this.cache.set(path, cached);
      return abortedOrValue(cached.value as T, options.signal);
    }

    let entry = this.inflight.get(path);
    if (entry && (entry.controller.signal.aborted || entry.generation !== this.generation)) {
      this.inflight.delete(path);
      entry = undefined;
    }
    if (!entry) {
      const controller = new AbortController();
      const created: InflightRead = {
        consumers: new Set<symbol>(),
        controller,
        promise: Promise.resolve(undefined),
        settled: false,
        generation: this.generation
      };
      created.promise = this.readFromNetwork<T>(path, controller.signal, options.timeoutMilliseconds)
        .then((value) => {
          if (!this.disposed && !controller.signal.aborted && created.generation === this.generation) this.cacheRead(path, value);
          return value;
        })
        .finally(() => {
          created.settled = true;
          if (this.inflight.get(path) === created) this.inflight.delete(path);
        });
      entry = created;
      this.inflight.set(path, created);
    } else {
      this.deduplicatedReads += 1;
    }
    return this.consumeInflight<T>(entry, options.signal);
  }

  private consumeInflight<T>(entry: InflightRead, signal?: AbortSignal): Promise<T> {
    if (signal?.aborted) return Promise.reject(abortError());
    const consumer = Symbol("studio-read");
    entry.consumers.add(consumer);
    return new Promise<T>((resolve, reject) => {
      const onAbort = () => {
        release();
        reject(abortError());
      };
      const release = () => {
        signal?.removeEventListener("abort", onAbort);
        entry.consumers.delete(consumer);
        if (!entry.settled && entry.consumers.size === 0) entry.controller.abort();
      };
      signal?.addEventListener("abort", onAbort, { once: true });
      entry.promise.then(
        (value) => {
          if (signal?.aborted) return;
          release();
          resolve(value as T);
        },
        (error: unknown) => {
          if (signal?.aborted) return;
          release();
          reject(error);
        }
      );
    });
  }

  private async readFromNetwork<T>(path: string, signal: AbortSignal, timeoutMilliseconds = 30_000): Promise<T> {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        return await this.fetchJson<T>("GET", path, undefined, signal, timeoutMilliseconds);
      } catch (error) {
        if (attempt > 0 || signal.aborted || !isRetryableReadError(error)) throw error;
        await delay(120, signal);
      }
    }
    throw new Error("Unreachable read retry state.");
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    this.invalidate();
    try {
      return await this.fetchJson<T>(method, path, body, undefined, 30_000);
    } finally {
      this.invalidate();
    }
  }

  private async fetchJson<T>(
    method: string,
    path: string,
    body: unknown,
    externalSignal: AbortSignal | undefined,
    timeoutMilliseconds: number
  ): Promise<T> {
    if (this.disposed) throw sessionClosedError();
    if (externalSignal?.aborted) throw abortError();
    const controller = new AbortController();
    this.activeRequests.add(controller);
    const abort = () => controller.abort();
    externalSignal?.addEventListener("abort", abort, { once: true });
    let timedOut = false;
    const timer = window.setTimeout(() => { timedOut = true; controller.abort(); }, Math.max(1, timeoutMilliseconds));
    try {
      const response = await this.fetcher(new URL(path, this.origin), {
        method,
        headers: {
          Accept: "application/json",
          ...(this.token ? { Authorization: this.authorizationHeader() } : {}),
          ...(body === undefined ? {} : { "Content-Type": "application/json" })
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
        credentials: "same-origin",
        redirect: "error",
        cache: "no-store"
      });
      if (controller.signal.aborted) throw abortError();
      if (!response.ok) {
        let payload: ControlErrorBody = {};
        try {
          const candidate: unknown = await response.json();
          if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) payload = candidate as ControlErrorBody;
        } catch { /* A missing or malformed error envelope has a safe HTTP fallback. */ }
        throw new StudioApiError(
          typeof payload.error?.code === "string" ? payload.error.code.slice(0, 128) : "http_error",
          typeof payload.error?.message === "string" ? payload.error.message.slice(0, 2_000) : `Syndra request failed with HTTP ${response.status}.`,
          response.status,
          typeof payload.error?.retryable === "boolean" ? payload.error.retryable : response.status >= 500
        );
      }
      const value = await response.json() as T;
      if (controller.signal.aborted) throw abortError();
      return value;
    } catch (error) {
      if (timedOut && !externalSignal?.aborted && !this.disposed) {
        throw new StudioApiError("request_timeout", method === "GET"
          ? "The local runtime did not respond in time. Retry this read when it is available."
          : "The runtime did not confirm this action. Check the run before trying again; the action was not retried.",
        408, method === "GET");
      }
      throw error;
    } finally {
      window.clearTimeout(timer);
      externalSignal?.removeEventListener("abort", abort);
      this.activeRequests.delete(controller);
    }
  }
}

export function bindBrowserFetch(): FetchLike {
  return window.fetch.bind(window);
}

export function validateStudioOrigin(value: string): URL {
  const url = new URL(value);
  const host = url.hostname.replace(/^\[|\]$/g, "");
  if (url.protocol !== "http:" || !["127.0.0.1", "::1"].includes(host)) {
    throw new Error("Syndra Studio must run from a numeric loopback HTTP origin.");
  }
  return new URL(url.origin);
}

function segment(value: string): string {
  if (!value || value === "." || value === ".." || value.includes("\0")) {
    throw new Error("Unsafe Syndra identifier.");
  }
  return encodeURIComponent(value);
}

function abortedOrValue<T>(value: T, signal?: AbortSignal): Promise<T> {
  return signal?.aborted ? Promise.reject(abortError()) : Promise.resolve(value);
}

function abortError(): DOMException {
  return new DOMException("Syndra request was cancelled.", "AbortError");
}

function sessionClosedError(): StudioApiError {
  return new StudioApiError("session_closed", "This Studio session has closed. Reconnect to the local runtime.", 401);
}

function isRetryableReadError(error: unknown): boolean {
  return error instanceof StudioApiError ? error.retryable : error instanceof TypeError;
}

function delay(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(abortError());
      return;
    }
    const timer = window.setTimeout(done, milliseconds);
    signal.addEventListener("abort", cancelled, { once: true });
    function done() {
      signal.removeEventListener("abort", cancelled);
      resolve();
    }
    function cancelled() {
      window.clearTimeout(timer);
      reject(abortError());
    }
  });
}
