import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { createClient, type Principal } from "./client";
import { ModelGovernance } from "./ModelGovernance";
import { canViewModelGovernance } from "./modelAccess";

const base = "/v1/models";
const date = "2026-01-01T00:00:00Z";
const owner: Principal = { tenant_id: "sandbox", id: "owner", role: "owner", agent_id: null };
const auditor = { ...owner, role: "auditor" };
const workload = { ...owner, role: "service_agent", agent_id: "worker" };

function fixture() {
  let budget = { revision: 1, monthly_tokens: 100, monthly_nano_usd: 50 };
  let policy = { revision: 1, enabled: true, max_input_tokens: 128, max_output_tokens: 10,
    input_nano_usd: 1, output_nano_usd: 2 };
  let entry = {
    id: "model-operation", agent_id: "model-worker", project: "demo", environment: "test", model_id: "local-model",
    price_revision: 1, reserved_tokens: 136, reserved_nano_usd: 536, state: "uncertain", cancel_requested: false,
    input_tokens: null as number | null, output_tokens: null as number | null, actual_nano_usd: null as number | null,
    usage_source: null as string | null, outcome_code: "provider_transport_failure",
    evidence_digest: null as string | null, updated_at: date,
  };
  const mutations: Array<[string, unknown]> = [];
  let conflict = false;
  const fetcher = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, options) => {
    const path = String(input);
    if (options?.method !== "GET") {
      const form = JSON.parse(String(options?.body));
      mutations.push([path, form]);
      if (path === base + "/budget") {
        if (conflict) return Response.json({ detail: "Model budget revision has changed" }, { status: 409 });
        budget = { revision: 2, monthly_tokens: form.monthly_tokens, monthly_nano_usd: form.monthly_nano_usd };
      } else if (path === base + "/policies/local-model") {
        policy = { ...form, revision: 2 };
      } else if (path === base + "/requests/model-operation/reconcile") {
        entry = { ...entry, state: "settled", input_tokens: form.input_tokens, output_tokens: form.output_tokens,
          actual_nano_usd: 0, usage_source: "operator_attested", outcome_code: "operator_not_accepted",
          evidence_digest: "fixture-evidence" };
      }
      return Response.json({});
    }
    if (path === base + "/budget") return Response.json({ budget, usage: {
      month: "2026-01-01", held_tokens: 10, held_nano_usd: 20, used_tokens: 55, used_nano_usd: 30,
    } });
    if (path === base + "/catalog") return Response.json({ items: [{
      model_id: "local-model", provider: "ollama", enabled: true, policy, last_outcome: null,
    }] });
    if (path === base + "/requests/model-operation") return Response.json(entry);
    if (path.startsWith(base + "/requests?")) return Response.json({
      items: !path.includes("state=uncertain") || entry.state === "uncertain" ? [entry] : [],
    });
    return Response.json({ detail: "Unexpected fixture request" }, { status: 500 });
  });
  return { client: createClient({ csrfToken: "local-preview-csrf" }), fetcher, mutations,
    setConflict: (value: boolean) => { conflict = value; } };
}

describe("Enterprise model governance", () => {
  it("publishes revisioned budgets and model policies and reports conflicts", async () => {
    const user = userEvent.setup();
    const api = fixture();
    render(<ModelGovernance client={api.client} principal={owner} />);
    const input = await screen.findByRole("spinbutton", { name: "Monthly token limit" });
    await user.clear(input);
    await user.type(input, "200");
    await user.click(screen.getByRole("button", { name: "Save budget" }));
    await screen.findByText("Model budget saved.");
    await screen.findByText("Monthly ceiling of 200 tokens", { exact: false });
    expect(api.mutations).toContainEqual([base + "/budget", {
      expected_revision: 1, monthly_tokens: 200, monthly_nano_usd: 50,
    }]);

    await user.click(await screen.findByRole("button", { name: "Publish model policy" }));
    await screen.findByText("Model policy published.");
    expect(api.mutations).toContainEqual([base + "/policies/local-model", {
      expected_revision: 1, enabled: true, max_input_tokens: 128, max_output_tokens: 10,
      input_nano_usd: 1, output_nano_usd: 2,
    }]);

    api.setConflict(true);
    await user.click(screen.getByRole("button", { name: "Save budget" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Model budget revision has changed");
  });

  it("filters uncertain dispatches and submits attested provider evidence", async () => {
    const user = userEvent.setup();
    const api = fixture();
    render(<ModelGovernance client={api.client} principal={owner} />);
    await user.selectOptions(screen.getByRole("combobox", { name: "Request status" }), "uncertain");
    await user.click(await screen.findByRole("button", { name: "model-operation" }));
    const detail = await screen.findByRole("region", { name: "Request accounting" });
    expect(detail).toHaveTextContent("Its reservation stays held");
    expect(within(detail).queryByRole("button", { name: "Request cancellation" })).not.toBeInTheDocument();
    await user.selectOptions(within(detail).getByRole("combobox", { name: "Provider outcome" }), "not_accepted");
    await user.type(within(detail).getByRole("textbox", { name: "Provider evidence reference" }), "records/request-1");
    await user.click(within(detail).getByRole("button", { name: "Record reconciliation" }));
    await screen.findByText("Provider usage reconciliation recorded.");
    await screen.findByText("Operator attested");
    expect(api.mutations).toContainEqual([base + "/requests/model-operation/reconcile", {
      outcome: "not_accepted", input_tokens: 0, output_tokens: 0, evidence_reference: "records/request-1",
    }]);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Record reconciliation" })).not.toBeInTheDocument());
  });

  it("limits auditor and workload operations to their server-side roles", async () => {
    const user = userEvent.setup();
    const api = fixture();
    const view = render(<ModelGovernance client={api.client} principal={auditor} />);
    await screen.findByText("Monthly ceiling", { exact: false });
    expect(screen.queryByRole("button", { name: "Save budget" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Publish model policy" })).not.toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "model-operation" }));
    expect(await screen.findByRole("region", { name: "Request accounting" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Record reconciliation" })).not.toBeInTheDocument();
    view.unmount();
    api.fetcher.mockRestore();

    const agent = fixture();
    render(<ModelGovernance client={agent.client} principal={workload} />);
    await screen.findByRole("button", { name: "model-operation" });
    expect(screen.queryByText("Organization model budget")).not.toBeInTheDocument();
    expect(agent.fetcher.mock.calls.every(([path]) => String(path).startsWith(base + "/requests"))).toBe(true);
    expect(canViewModelGovernance({ ...auditor, scope: { project: "restricted", environment: null } })).toBe(false);
  });
});
