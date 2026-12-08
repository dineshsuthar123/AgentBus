import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { AuditAdministration } from "./AuditAdministration";
import type { Client } from "./client";

const checkpoint = (sequence: number) => ({
  sequence, witness_id: "records-office", registered_at: "2026-10-01T00:00:00Z",
});

function setup(role: string) {
  let anchors = [checkpoint(7), checkpoint(9)];
  const get = vi.fn(async () => ({
    retention_days: 30, retired_through: 0, head_sequence: 12,
    candidate_sequence: 9, witnesses: ["records-office"],
  }));
  const list = vi.fn(async (path: string) => path.endsWith("/anchors") ? anchors : []);
  const mutate = vi.fn(async () => ({}));
  const client = { get, list, mutate } as unknown as Client;
  render(<AuditAdministration client={client} role={role} onChanged={vi.fn()} />);
  return { list, mutate, reverseAnchors: () => { anchors = [...anchors].reverse(); } };
}

describe("AuditAdministration", () => {
  it("lets an auditor inspect evidence without offering retention or hold changes", async () => {
    setup("auditor");
    expect(await screen.findByText("30 days")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Get checkpoint request" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create legal hold" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retire audit prefix" })).not.toBeInTheDocument();
  });

  it("uses the confirmed checkpoint even if the anchor list reorders", async () => {
    const user = userEvent.setup();
    const state = setup("owner");
    const selection = await screen.findByRole("combobox", { name: "Retirement checkpoint" });
    await user.selectOptions(selection, "7:records-office");
    const witnessPane = screen.getByRole("heading", { name: "Registered witness receipts" }).parentElement;
    expect(witnessPane).not.toBeNull();
    state.reverseAnchors();
    await user.click(within(witnessPane!).getByRole("button", { name: "Refresh records" }));
    await waitFor(() =>
      expect(within(selection).getAllByRole("option").map((option) => option.getAttribute("value"))).toEqual([
        "", "9:records-office", "7:records-office",
      ]),
    );
    await user.click(screen.getByRole("button", { name: "Retire audit prefix" }));
    expect(state.mutate).not.toHaveBeenCalled();
    await user.click(screen.getByRole("checkbox", { name: /permanently retire/i }));
    await user.click(screen.getByRole("button", { name: "Retire audit prefix" }));
    await waitFor(() => expect(state.mutate).toHaveBeenCalledWith("/v1/audit/retention/sweep", "POST", {
      through_sequence: 7, witness_id: "records-office",
    }));
  });
});
