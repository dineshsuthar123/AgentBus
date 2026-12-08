import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { WorkflowAdministration } from "./WorkflowAdministration";
import type { Client } from "./client";

it("shows the pinned verification input and submits the server's exact approval fingerprint", async () => {
  const fingerprint = "a".repeat(64);
  const run = {
    id: "run-1", definition_id: "supply", revision: 2, requester_id: "operator-1", status: "running",
    paused: false, cancel_requested: false,
    steps: [{ id: "step-1", workflow_step: "verify", worker_pool: "default", status: "queued",
      attempt: 0, fence: 0, approval_role: "approver", approval_fingerprint: fingerprint, result: null,
      error_code: null, action_binding: { action_id: "action-1", fingerprint: "b".repeat(64) } }],
  };
  const mutation = vi.fn();
  const client: Client = {
    list: async <T,>(path: string) => (path.endsWith("/workflow-runs") ? [run] : []) as T[],
    get: async <T,>(path: string) => (path.endsWith("/supply/2") ? {
      definition: { steps: [{ id: "verify", depends_on: [], payload: { document: { stage: "review" } } }] },
    } : run) as T,
    mutate: async <T,>(...args: Parameters<Client["mutate"]>) => {
      mutation(...args);
      return { ...run, status: "succeeded" } as T;
    },
  };
  const user = userEvent.setup();
  render(<WorkflowAdministration client={client} principal={{
    tenant_id: "tenant-1", id: "reviewer-1", role: "approver", agent_id: null,
  }} />);
  await user.click(await screen.findByRole("button", { name: "supply" }));
  await user.click(await screen.findByRole("button", { name: "verify" }));
  expect(await screen.findByText(fingerprint)).toBeInTheDocument();
  expect(await screen.findByLabelText("Pinned step input")).toHaveTextContent("review");
  expect(screen.getByLabelText("Bound action")).toHaveTextContent("action-1");
  expect(screen.queryByRole("button", { name: "Cancel run" })).toBeNull();
  await user.click(screen.getByLabelText("I reviewed the pinned input and prerequisite results."));
  await user.click(screen.getByRole("button", { name: "Approve step" }));
  expect(mutation).toHaveBeenCalledExactlyOnceWith(
    "/v1/runtime/workflow-runs/run-1/steps/verify/approval", "POST", { fingerprint, decision: "approve" },
  );
});
