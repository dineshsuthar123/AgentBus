const version = "2026-07-28";
type ObjectValue = Record<string, unknown>;
type MirroredValue = string | number | boolean;

export interface ToolOptions {
  idempotencyKey?: string;
  traceparent?: string;
  mirroredParameters?: Record<string, MirroredValue>;
  signal?: AbortSignal;
}

export class GatewayError extends Error {
  readonly status: number;
  readonly code: number;
  readonly actionId?: string;

  constructor(status: number, code: number, message: string, actionId?: string) {
    super(message);
    this.name = "GatewayError";
    this.status = status;
    this.code = code;
    this.actionId = actionId;
  }
}

function asObject(value: unknown): ObjectValue | undefined {
  if (value !== null && typeof value === "object" && !Array.isArray(value)) {
    return value as ObjectValue;
  }
  return undefined;
}

function headerText(value: MirroredValue): string {
  if (typeof value === "number" && !Number.isSafeInteger(value)) {
    throw new TypeError("MCP header numbers must be safe integers");
  }
  const text = String(value);
  const hasSentinel = text.startsWith("=?base64?") && text.endsWith("?=");
  if (!hasSentinel && /^[\t\x20-\x7e]*$/.test(text) && text === text.trim()) {
    return text;
  }
  let binary = "";
  for (const byte of new TextEncoder().encode(text)) {
    binary += String.fromCharCode(byte);
  }
  return `=?base64?${btoa(binary)}?=`;
}

export function validateEndpoint(endpoint: string): URL {
  const url = new URL(endpoint);
  const development = url.protocol === "http:" &&
    (url.hostname === "127.0.0.1" || url.hostname === "[::1]");
  if ((!development && url.protocol !== "https:") ||
      url.username || url.password || url.hash || url.search) {
    throw new TypeError("Use an HTTPS gateway URL or an explicit loopback development URL");
  }
  return url;
}

export class GatewayClient {
  readonly #endpoint: URL;
  readonly #bearer: string;

  constructor(endpoint: string, bearer: string) {
    this.#endpoint = validateEndpoint(endpoint);
    this.#bearer = bearer;
  }

  discover(signal?: AbortSignal): Promise<ObjectValue> {
    return this.#request("server/discover", {}, { signal });
  }

  listTools(signal?: AbortSignal): Promise<ObjectValue> {
    return this.#request("tools/list", {}, { signal });
  }

  callTool(name: string, args: ObjectValue, options: ToolOptions = {}): Promise<ObjectValue> {
    return this.#request("tools/call", { name, arguments: args }, options, name);
  }

  readResource(uri: string, signal?: AbortSignal): Promise<ObjectValue> {
    return this.#request("resources/read", { uri }, { signal }, uri);
  }

  getPrompt(name: string, args: Record<string, string>, signal?: AbortSignal): Promise<ObjectValue> {
    return this.#request("prompts/get", { name, arguments: args }, { signal }, name);
  }

  async #request(
    method: string, params: ObjectValue, options: ToolOptions, target?: string,
  ): Promise<ObjectValue> {
    const id = crypto.randomUUID();
    const headers = new Headers({
      Authorization: `Bearer ${this.#bearer}`,
      Accept: "application/json, text/event-stream",
      "Content-Type": "application/json",
      "MCP-Protocol-Version": version,
      "Mcp-Method": method,
    });
    if (target !== undefined) headers.set("Mcp-Name", headerText(target));
    for (const [header, value] of Object.entries(options.mirroredParameters ?? {})) {
      headers.set(`Mcp-Param-${header}`, headerText(value));
    }
    const metadata: ObjectValue = {
      "io.modelcontextprotocol/protocolVersion": version,
      "io.modelcontextprotocol/clientCapabilities": {},
      "io.modelcontextprotocol/clientInfo": { name: "syndra-typescript", version: "1" },
    };
    if (options.idempotencyKey !== undefined) {
      metadata["com.syndra/idempotencyKey"] = options.idempotencyKey;
    }
    if (options.traceparent !== undefined) {
      metadata.traceparent = options.traceparent;
      headers.set("traceparent", options.traceparent);
    }

    const deadline = AbortSignal.timeout(45_000);
    const response = await fetch(this.#endpoint, {
      method: "POST",
      redirect: "error",
      credentials: "omit",
      headers,
      body: JSON.stringify({ jsonrpc: "2.0", method, id, params: { ...params, _meta: metadata } }),
      signal: options.signal ? AbortSignal.any([options.signal, deadline]) : deadline,
    });
    const document = asObject(await readDocument(response));
    if (document?.jsonrpc === "2.0") {
      const error = asObject(document.error);
      if (error && typeof error.code === "number" && typeof error.message === "string" &&
          (document.id === undefined || document.id === id)) {
        const actionId = asObject(error.data)?.actionId;
        throw new GatewayError(response.status, error.code, error.message,
          typeof actionId === "string" ? actionId : undefined);
      }
      const result = asObject(document.result);
      if (response.ok && document.id === id && result) return result;
    }
    throw new GatewayError(response.status, -32603, "Unexpected gateway response");
  }
}

export async function readDocument(response: Response): Promise<unknown> {
  if (!response.body || response.headers.get("content-type")?.split(";")[0] !== "application/json") {
    throw new GatewayError(response.status, -32603, "Expected a Syndra JSON response");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let bytes = 0;
  let text = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > 5_242_880) {
        await reader.cancel();
        throw new GatewayError(response.status, -32603, "Gateway result exceeds the SDK size limit");
      }
      text += decoder.decode(value, { stream: true });
    }
    return JSON.parse(text + decoder.decode()) as unknown;
  } finally {
    reader.releaseLock();
  }
}
