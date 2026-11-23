import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { AgentsView } from "./Agents";
import { createClient, type Agent, type Principal } from "./client";

const created = "2026-01-01T00:00:00Z";
const expiration = "2026-01-01T01:00:00Z";
const endpoint = "/v1/agents/billing-worker/credentials";
const owner: Principal = { tenant_id: "example", id: "owner", role: "owner", agent_id: null };
const scopedDeveloper: Principal = {
  tenant_id: "example", id: "workload-developer", role: "developer", agent_id: null,
  scope: { project: "delivery", environment: "production" },
};
const agent: Agent = {
  id: "billing-worker", name: "Billing worker", project: "delivery", environment: "production",
  enabled: true, owner_id: scopedDeveloper.id, capabilities: [], created_at: created, updated_at: created,
};
const otherAgent: Agent = { ...agent, id: "test-worker", name: "Test worker", environment: "testing" };

function fixture(agents = [agent, otherAgent], finishIssue?: () => Promise<void>) {
  const initial = { id: "current", status: "ACTIVE", created_at: created, expires_at: expiration, revoked_at: null as string | null };
  let credentials = [
    initial, { ...initial, id: "expired", status: "EXPIRED" },
    { ...initial, id: "revoked", status: "REVOKED", revoked_at: expiration },
  ];
  const requests = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, options) => {
    const path = String(input);
    if (path === "/v1/agents") return Response.json({ items: agents });
    if (path === endpoint && options?.method === "GET") return Response.json({ items: credentials });
    if (path === "/v1/agents/test-worker/credentials") return Response.json({ items: [] });
    if (path === endpoint && options?.method === "POST") {
      if (finishIssue) await finishIssue();
      credentials = [{ ...initial, id: "issued" }, ...credentials];
      return Response.json({ id: "issued", token: "synthetic-issued-token", expires_at: expiration }, { status: 201 });
    }
    if (path === endpoint + "/current/rotate" && options?.method === "POST") {
      initial.status = "REVOKED";
      initial.revoked_at = expiration;
      credentials = [{ ...initial, id: "replacement", status: "ACTIVE", revoked_at: null }, ...credentials];
      return Response.json({ id: "replacement", token: "synthetic-rotated-token", expires_at: expiration }, { status: 201 });
    }
    if (path === endpoint + "/replacement" && options?.method === "DELETE") {
      const item = credentials.find((record) => record.id === "replacement")!;
      item.status = "REVOKED";
      item.revoked_at = expiration;
      return new Response(null, { status: 204 });
    }
    return Response.json({ detail: "Unexpected request" }, { status: 500 });
  });
  return { client: createClient({ csrfToken: "synthetic-csrf" }), requests };
}

describe("Enterprise workload credentials", () => {
  it("shows metadata, asks before rotation or revocation, and removes the one-time token when hidden", async () => {
    const { client, requests } = fixture();
    render(<AgentsView client={client} principal={owner} />);
    await userEvent.click(await screen.findByRole("button", { name: "Billing worker" }));
    expect(await screen.findByRole("button", { name: "Rotate credential current" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Revoke credential expired" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Rotate credential expired" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Revoke credential revoked" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("One-time workload token")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Rotate credential current" }));
    const rotation = screen.getByRole("region", { name: "Confirm credential rotation" });
    expect(rotation).toHaveTextContent("immediately revokes the current credential");
    expect(within(rotation).getByRole("button", { name: "Cancel" })).toHaveFocus();
    expect(requests.mock.calls.every(([, options]) => options?.method === "GET")).toBe(true);
    await userEvent.click(within(rotation).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("region", { name: "Confirm credential rotation" })).not.toBeInTheDocument();
    expect(requests.mock.calls.some(([input]) => input === endpoint + "/current/rotate")).toBe(false);

    await userEvent.click(screen.getByRole("button", { name: "Rotate credential current" }));
    await userEvent.click(screen.getByRole("button", { name: "Confirm rotation" }));
    const secret = await screen.findByLabelText("One-time workload token");
    expect(secret).toHaveValue("synthetic-rotated-token");
    expect(secret).toHaveFocus();
    const rotationRequest = requests.mock.calls.find(([input]) => input === endpoint + "/current/rotate")?.[1];
    expect(rotationRequest?.method).toBe("POST");
    expect(rotationRequest?.body).toBe(JSON.stringify({ ttl_seconds: 3600 }));
    expect(new Headers(rotationRequest?.headers).get("X-Syndra-CSRF")).toBe("synthetic-csrf");
    await userEvent.click(screen.getByRole("button", { name: "Hide token" }));
    expect(screen.queryByLabelText("One-time workload token")).not.toBeInTheDocument();

    await userEvent.click(await screen.findByRole("button", { name: "Revoke credential replacement" }));
    expect(screen.getByRole("region", { name: "Confirm credential revocation" })).toHaveTextContent("immediately cuts off access");
    expect(requests.mock.calls.some(([, options]) => options?.method === "DELETE")).toBe(false);
    await userEvent.click(screen.getByRole("button", { name: "Confirm revocation" }));
    await screen.findByText("Credential revoked.");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Revoke credential replacement" })).not.toBeInTheDocument());
    expect(requests.mock.calls.some(([input, options]) => input === endpoint + "/replacement" && options?.method === "DELETE")).toBe(true);
  });

  it("lets a scoped developer rotate owned workloads within the assigned environment", async () => {
    const { client, requests } = fixture();
    const view = render(<AgentsView client={client} principal={scopedDeveloper} />);
    await userEvent.click(await screen.findByRole("button", { name: "Billing worker" }));
    expect(await screen.findByRole("button", { name: "Rotate credential current" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /Issue one-hour|Revoke credential/ })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Test worker" }));
    expect(screen.queryByRole("heading", { name: "Workload credentials" })).not.toBeInTheDocument();
    expect(requests.mock.calls.some(([input]) => input === "/v1/agents/test-worker/credentials")).toBe(false);
    view.rerender(<AgentsView client={client} principal={{ ...scopedDeveloper, role: "viewer" }} />);
    await userEvent.click(screen.getByRole("button", { name: "Billing worker" }));
    expect(screen.queryByRole("heading", { name: "Workload credentials" })).not.toBeInTheDocument();
    expect(requests.mock.calls.filter(([input]) => input === endpoint)).toHaveLength(1);
  });

  it("allows rotation through a supplemental scope while keeping organization paths restricted", async () => {
    const { client, requests } = fixture();
    const main = { project: "research", environment: null };
    render(<AgentsView client={client} principal={{
      ...scopedDeveloper, scope: main, resource_scopes: [main, { project: "delivery", environment: "production" }],
    }} />);
    await userEvent.click(await screen.findByRole("button", { name: "Billing worker" }));
    expect(await screen.findByRole("button", { name: "Rotate credential current" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /Register agent|Issue one-hour|Revoke credential/ })).not.toBeInTheDocument();
    expect(requests.mock.calls.some(([input]) => input === endpoint)).toBe(true);
  });

  it("discards an issued token if the owner changes profiles while the request is pending", async () => {
    let deliver!: () => void;
    const pending = new Promise<void>((resolve) => { deliver = resolve; });
    const { client, requests } = fixture(undefined, () => pending);
    render(<AgentsView client={client} principal={owner} />);
    await userEvent.click(await screen.findByRole("button", { name: "Billing worker" }));
    await userEvent.click(screen.getByRole("button", { name: "Issue one-hour credential" }));
    expect(requests.mock.calls.some(([input, options]) => input === endpoint && options?.method === "POST")).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: "Test worker" }));
    await act(async () => { deliver(); });
    expect(screen.queryByLabelText("One-time workload token")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Billing worker" }));
    await screen.findByRole("button", { name: "Rotate credential issued" });
    expect(screen.queryByLabelText("One-time workload token")).not.toBeInTheDocument();
  });
});
