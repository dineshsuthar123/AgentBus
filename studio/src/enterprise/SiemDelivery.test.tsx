import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createClient } from "./client";
import { Investigations } from "./Security";
import { SiemDelivery } from "./SiemDelivery";

const collectors = "/v1/security/siem/collectors";
const central = collectors + "/central";
const history = central + "/deliveries";

function delivery(sequence: number, state: "dead" | "pending" | "delivered") {
  return {
    sequence, state, attempts: state === "dead" ? 5 : 0,
    due_at: "2026-11-22T00:20:00Z", last_attempt_at: "2026-11-22T00:13:00Z",
    last_status: state === "dead" ? 503 : null, last_error: null,
  };
}

function fixture({ enabled = false, configuration = "available", rejectRetry = false } = {}) {
  let status = { id: "central", enabled, configuration };
  let latest = delivery(25, "dead");
  const recentSuccess = delivery(17, "delivered");
  const older = delivery(9, "dead");
  const requests = vi.fn(async (path: string, options: RequestInit = {}) => {
    const url = new URL(path, "https://studio.test");
    const method = options.method ?? "GET";
    if (url.pathname === collectors && method === "GET") {
      return Response.json({ items: [status, { id: "unconfigured", enabled: false, configuration: "missing" }] });
    }
    if (url.pathname === central && method === "PUT") {
      status = { ...status, ...JSON.parse(String(options.body)) };
      return Response.json(status);
    }
    if (url.pathname === history && method === "GET") {
      const state = url.searchParams.get("state");
      if (url.searchParams.has("before_sequence")) return Response.json({ items: [older], next_before_sequence: null });
      const items = [latest, recentSuccess].filter((item) => !state || item.state === state);
      return Response.json({ items, next_before_sequence: state === "dead" && items.length ? 25 : null });
    }
    if (url.pathname === history + "/25/retry" && method === "POST") {
      if (rejectRetry) return Response.json({ detail: "Only dead-letter deliveries can be retried" }, { status: 409 });
      latest = delivery(25, "pending");
      return Response.json(latest);
    }
    if (url.pathname === "/v1/security/alerts" || url.pathname === "/v1/security/incidents" ||
      url.pathname === collectors + "/unconfigured/deliveries") {
      return Response.json({ items: [], next_before_sequence: null });
    }
    return Response.json({ detail: "Unexpected test route" }, { status: 404 });
  });
  vi.stubGlobal("fetch", requests);
  return { client: createClient("preview-operator"), requests };
}

afterEach(() => vi.unstubAllGlobals());

describe("SIEM delivery in Studio", () => {
  it("lets an owner enable a collector and requeue a dead-letter delivery", async () => {
    const { client, requests } = fixture();
    const user = userEvent.setup();
    render(<Investigations client={client} role="owner" openAction={vi.fn()} />);
    expect(screen.getByRole("heading", { name: "SIEM delivery" })).toBeInTheDocument();
    expect(await screen.findByText("HTTP 503")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry delivery 25" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Enable collector" }));
    expect(await screen.findByText("Collector enabled.")).toBeInTheDocument();
    expect(requests).toHaveBeenCalledWith(central, expect.objectContaining({
      method: "PUT", body: '{"enabled":true}',
    }));

    await user.click(await screen.findByRole("button", { name: "Retry delivery 25" }));
    expect(await screen.findByText("Delivery requeued.")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Retry delivery 25" })).not.toBeInTheDocument());
    expect(requests).toHaveBeenCalledWith(history + "/25/retry", expect.objectContaining({ method: "POST" }));
    expect(await screen.findByText("Pending", { selector: ".ent-status" })).toBeInTheDocument();
  });

  it("gives an auditor read-only access to filtered and paged history", async () => {
    const { client, requests } = fixture({ enabled: true });
    const user = userEvent.setup();
    render(<SiemDelivery client={client} role="auditor" />);
    await screen.findByText("HTTP 503");
    expect(screen.queryByRole("button", { name: "Disable collector" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry delivery 25" })).not.toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "Delivery status" }), "dead");
    await user.click(await screen.findByRole("button", { name: "Next page" }));
    expect(await screen.findByRole("cell", { name: "9" })).toBeInTheDocument();
    expect(requests).toHaveBeenCalledWith(history + "?state=dead&before_sequence=25",
      expect.objectContaining({ method: "GET" }));
    await user.click(screen.getByRole("button", { name: "Previous page" }));
    expect(await screen.findByRole("cell", { name: "25" })).toBeInTheDocument();
    expect(screen.queryByRole("cell", { name: "17" })).not.toBeInTheDocument();
  });

  it("lets a security administrator disable a changed destination and blocks enablement until approval", async () => {
    const { client, requests } = fixture({ enabled: true, configuration: "changed" });
    const user = userEvent.setup();
    render(<SiemDelivery client={client} role="security_admin" />);
    expect(await screen.findByText("Configuration changed")).toBeInTheDocument();
    await screen.findByText("HTTP 503");
    expect(screen.queryByRole("button", { name: "Retry delivery 25" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Disable collector" }));
    expect(await screen.findByRole("button", { name: "Enable collector" })).toBeDisabled();
    expect(requests).toHaveBeenCalledWith(central, expect.objectContaining({
      method: "PUT", body: '{"enabled":false}',
    }));

    await user.selectOptions(screen.getByRole("combobox", { name: "Collector" }), "unconfigured");
    expect(await screen.findByText("Configuration missing")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Enable collector" })).toBeDisabled();
    expect(await screen.findByText("No deliveries match this view.")).toBeInTheDocument();
  });

  it("shows a rejected retry without replacing the recorded delivery state", async () => {
    const { client } = fixture({ enabled: true, rejectRetry: true });
    const user = userEvent.setup();
    render(<SiemDelivery client={client} role="owner" />);
    await user.click(await screen.findByRole("button", { name: "Retry delivery 25" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Only dead-letter deliveries can be retried");
    expect(screen.getByText("HTTP 503")).toBeInTheDocument();
  });

  it.each(["admin", "operator", "viewer"])("does not load SIEM data for %s", (role) => {
    const { client, requests } = fixture();
    render(<SiemDelivery client={client} role={role} />);
    expect(screen.queryByRole("heading", { name: "SIEM delivery" })).not.toBeInTheDocument();
    expect(requests).not.toHaveBeenCalled();
  });
});
