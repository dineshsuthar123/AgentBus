import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { createClient, type ResourceScope } from "./client";
import { ResourceScopeAdministration } from "./ResourceScopeAdministration";

describe("Project access administration", () => {
  it("edits the full grant set and confirms restoration of organization-wide access", async () => {
    const path = "/v1/members/jane/resource-scopes";
    let grants: ResourceScope[] = [
      { project: "delivery", environment: null },
      { project: "operations", environment: "testing" },
    ];
    const requests = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, options) => {
      if (input === "/v1/members/resource-scopes" && options?.method === "GET") {
        return Response.json({ items: grants.length ? [{ principal_id: "jane", ...grants[0], scopes: grants }] : [] });
      }
      if (input === path && options?.method === "PUT") {
        grants = (JSON.parse(String(options.body)) as { scopes: ResourceScope[] }).scopes;
        return Response.json({ scopes: grants });
      }
      if (input === path && options?.method === "DELETE") {
        grants = [];
        return new Response(null, { status: 204 });
      }
      return Response.json({ detail: "Unexpected request" }, { status: 500 });
    });
    render(<ResourceScopeAdministration client={createClient("synthetic-owner-token")} />);

    expect(await screen.findByText("delivery · All environments")).toBeVisible();
    expect(screen.getByText("operations · testing")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Edit project access" }));
    expect(screen.getByLabelText("Member ID")).toHaveValue("jane");
    expect(screen.getByDisplayValue("operations")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Add grant" }));
    const newProject = screen.getAllByLabelText("Project", { exact: true }).at(-1)!;
    const newEnvironment = screen.getAllByLabelText("Environment", { exact: true }).at(-1)!;
    await userEvent.type(newProject, "research");
    await userEvent.type(newEnvironment, "production");
    await userEvent.click(screen.getByRole("button", { name: "Save project access" }));
    expect(await screen.findByText("research · production")).toBeVisible();
    const submitted = requests.mock.calls.find(([input, options]) => input === path && options?.method === "PUT")?.[1];
    expect(JSON.parse(String(submitted?.body))).toEqual({ scopes: [
      { project: "delivery", environment: null },
      { project: "operations", environment: "testing" },
      { project: "research", environment: "production" },
    ] });

    await userEvent.click(screen.getByRole("button", { name: "Restore organization-wide access" }));
    const confirmation = screen.getByRole("region", { name: "Confirm organization-wide access" });
    expect(confirmation).toHaveTextContent("all projects and environments for jane");
    expect(requests.mock.calls.some(([, options]) => options?.method === "DELETE")).toBe(false);
    await userEvent.click(within(confirmation).getByRole("button", { name: "Confirm restoration" }));
    expect(await screen.findByText("No member roles are restricted to project resources.")).toBeVisible();
    expect(requests.mock.calls.some(([input, options]) => input === path && options?.method === "DELETE")).toBe(true);
  });
});
