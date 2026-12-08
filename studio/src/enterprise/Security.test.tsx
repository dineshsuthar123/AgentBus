import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createClient } from "./client";
import { Investigations } from "./Security";

const alertsPath = "/v1/security/alerts";
const incidentsPath = "/v1/security/incidents";
const alert = {
  id: "alert-overdue", agent_id: "service-one", action_id: "action-one",
  severity: "HIGH", rule: "dispatch_timeout", state: "OPEN", created_at: "2026-11-22T00:10:00Z",
};
const escalationPath = `${alertsPath}/${alert.id}`;
const escalationTrace = "12".repeat(16);
const dispatchTrace = "57".repeat(16);
const digest = "ab".repeat(32);
const incident = {
  id: "case-one", title: "Investigate dispatch timeout", state: "OPEN", assignee_id: null,
  created_at: "2026-11-22T00:20:00Z", updated_at: "2026-11-22T00:20:00Z",
};
const escalation = {
  alert_id: alert.id, incident_id: incident.id, escalated_at: incident.created_at,
  escalated_by: "responder", audit_sequence: 24, audit_digest: digest, trace_id: escalationTrace,
};
const caseDetail = {
  ...incident,
  escalation,
  timeline: [{
    sequence: 24, kind: "security.alert.escalated", created_at: incident.created_at, actor_id: "responder",
  }],
  action_provenance: [{
    action_id: alert.action_id, operation: "external.inspect", policy_version: 4, fingerprint: "8c".repeat(32),
    decision: "ALLOW", state: "DISPATCHED", verification_state: "UNCERTAIN",
    dispatched_at: "2026-11-22T00:10:00Z", trace_id: dispatchTrace,
  }],
};

function fixture(role: string, { existing = false, lookupFailure = false } = {}) {
  let escalated = existing;
  let unavailable = lookupFailure;
  let manualCase: typeof incident | undefined;
  const openAction = vi.fn();
  const requests = vi.fn(async (path: string, options: RequestInit = {}) => {
    switch (path) {
      case alertsPath:
        return Response.json({ items: [alert] });
      case escalationPath + "/escalation":
        if (unavailable) {
          unavailable = false;
          return Response.json({ detail: "Escalation evidence temporarily unavailable" }, { status: 503 });
        }
        return escalated
          ? Response.json({ incident, escalation })
          : Response.json({ detail: "Alert escalation not found" }, { status: 404 });
      case escalationPath + "/escalate": {
        const status = escalated ? 200 : 201;
        escalated = true;
        return Response.json({ incident, escalation }, { status });
      }
      case incidentsPath: {
        if (options.method === "POST") {
          const { title } = JSON.parse(String(options.body));
          manualCase = { ...incident, id: "case-manual", title };
          return Response.json(manualCase, { status: 201 });
        }
        return Response.json({ items: [...(escalated ? [incident] : []), ...(manualCase ? [manualCase] : [])] });
      }
      case incidentsPath + "/case-one":
        return Response.json(caseDetail);
      case incidentsPath + "/case-manual":
        return Response.json({ ...manualCase, timeline: [], escalation: null, action_provenance: [] });
      case "/v1/security/siem/collectors":
        return Response.json({ items: [] });
      default:
        return Response.json({ detail: "Unexpected test route" }, { status: 404 });
    }
  });
  vi.stubGlobal("fetch", requests);
  render(<Investigations client={createClient("preview-operator")} role={role} openAction={openAction} />);
  return { requests, openAction };
}

afterEach(() => vi.unstubAllGlobals());

async function selectAlert(user: ReturnType<typeof userEvent.setup>) {
  const list = screen.getByRole("heading", { name: "Security alerts" }).closest("section")!;
  await user.click(await within(list).findByRole("button", { name: alert.rule }));
}

describe("Studio investigations", () => {
  it("escalates the selected alert and opens the canonical case with trace and action provenance", async () => {
    const { requests, openAction } = fixture("security_admin");
    const user = userEvent.setup();
    await selectAlert(user);
    await user.click(await screen.findByRole("button", { name: "Escalate to incident" }));
    expect(await screen.findByRole("heading", { name: "Incident timeline" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Action provenance" })).toBeInTheDocument();
    expect(screen.getByText(escalationTrace)).toBeInTheDocument();
    expect(screen.getByText(dispatchTrace)).toBeInTheDocument();
    expect(screen.getByText(digest)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open escalation case" })).toBeInTheDocument();
    expect(requests).toHaveBeenCalledWith(escalationPath + "/escalate", expect.objectContaining({
      method: "POST", body: "{}",
    }));
    await user.click(screen.getByRole("button", { name: "external.inspect" }));
    expect(openAction).toHaveBeenCalledWith(alert.action_id);
  });

  it("allows an auditor to inspect the stored case without write controls", async () => {
    const { requests } = fixture("auditor", { existing: true });
    const user = userEvent.setup();
    await selectAlert(user);
    await user.click(await screen.findByRole("button", { name: "Open escalation case" }));
    expect(await screen.findByRole("heading", { name: "Incident timeline" })).toBeInTheDocument();
    for (const name of ["Escalate to incident", "Open incident", "Save incident"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    expect(requests.mock.calls.every(([, options]) => options?.method === "GET")).toBe(true);
  });

  it("keeps manual incident creation available with the alert selected", async () => {
    const { requests } = fixture("owner", { existing: true });
    const user = userEvent.setup();
    await selectAlert(user);
    await screen.findByRole("button", { name: "Open escalation case" });
    await user.type(screen.getByLabelText("New incident title"), "Manual follow-up");
    await user.click(screen.getByRole("button", { name: "Open incident" }));
    expect(await screen.findByRole("heading", { name: "Incident timeline" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Manual follow-up" })).toBeInTheDocument();
    expect(requests).toHaveBeenCalledWith(incidentsPath, expect.objectContaining({
      method: "POST", body: JSON.stringify({ title: "Manual follow-up", alerts: [alert.id] }),
    }));
    expect(requests.mock.calls.some(([path]) => path.endsWith("/escalate"))).toBe(false);
    expect(screen.getByRole("heading", { name: "SIEM delivery" })).toBeInTheDocument();
  });

  it("offers a retry when escalation lookup fails", async () => {
    fixture("operator", { lookupFailure: true });
    const user = userEvent.setup();
    await selectAlert(user);
    expect(await screen.findByRole("alert")).toHaveTextContent("Escalation evidence temporarily unavailable");
    expect(screen.queryByRole("button", { name: "Escalate to incident" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry escalation lookup" }));
    expect(await screen.findByRole("button", { name: "Escalate to incident" })).toBeInTheDocument();
  });

  it("does not request an escalation when the role cannot read incident cases", async () => {
    const { requests } = fixture("viewer", { existing: true });
    const user = userEvent.setup();
    await selectAlert(user);
    expect(screen.queryByRole("heading", { name: "Incident cases" })).not.toBeInTheDocument();
    expect(requests.mock.calls.some(([path]) => path.endsWith("/escalation"))).toBe(false);
  });
});
