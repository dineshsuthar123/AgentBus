import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { EnterpriseStudio } from "./EnterpriseStudio";

const principal = { tenant_id: "disposable-org", id: "reader", role: "owner", agent_id: null };
const browserBootstrap = { oidc_enabled: false, preview_token_allowed: true, session: null };
const action = {
  id: "action-1", agent_id: "agent-7", operation: "mcp:inventory:update", resource: "inventory/41",
  fingerprint: "8d0ee88c6c46029e", policy_version: 2, decision: "REQUIRE_APPROVAL",
  state: "PENDING_APPROVAL", verification_state: null, created_at: "2026-01-01T00:00:00Z",
  arguments: { expected_revision: 4 }, approvals: [],
};

function reply(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}
async function signIn(user: ReturnType<typeof userEvent.setup>) {
  await user.type(await screen.findByLabelText("Access token"), "dev-token");
  await user.click(screen.getByRole("button", { name: "Connect" }));
}
afterEach(() => {
  vi.unstubAllGlobals();
  window.location.hash = "";
  delete document.documentElement.dataset.theme;
});

describe("enterprise session", () => {
  it("uses the isolated API, shows server-owned empty states, and clears the session on revocation", async () => {
    let revoked = false;
    const fetcher = vi.fn(async (...[path]: [string, RequestInit?]) => {
      if (path === "/v1/browser/session") return reply(browserBootstrap);
      if (revoked) return reply({ detail: "Rejected" }, 401);
      if (path === "/v1/me") return reply(principal);
      return reply({ items: [] });
    });
    vi.stubGlobal("fetch", fetcher);
    const user = userEvent.setup();
    render(<EnterpriseStudio />);
    await signIn(user);
    expect(await screen.findByRole("heading", { name: "Command center" })).toBeInTheDocument();
    expect(await screen.findByText("No actions have been recorded.")).toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledWith("/v1/me", expect.objectContaining({
      headers: expect.any(Headers), credentials: "omit", redirect: "error", cache: "no-store",
    }));
    const headers = fetcher.mock.calls.find(([path]) => path === "/v1/me")!;
    expect(new Headers(headers[1]?.headers).get("Authorization")).toBe("Bearer dev-token");
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(fetcher.mock.calls.every(([path]) => path.startsWith("/v1/"))).toBe(true);
    revoked = true;
    await user.click(screen.getByRole("link", { name: "Agent registry" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/expired or was revoked/);
    expect(screen.getByLabelText("Access token")).toHaveValue("");
  });

  it("shows distinct confirmations for audit publication", async () => {
    const fetcher = vi.fn(async (path: string) => {
      if (path === "/v1/browser/session") return reply(browserBootstrap);
      if (path === "/v1/me") return reply(principal);
      if (path === "/v1/observability/summary") return reply({
        audit_checkpoint: {
          committed_size: 9, indexed_size: 6, published_size: 3, signature_confirmed_size: 3,
          witness_read_confirmed_size: 3, archive_read_confirmed_size: 3, oldest_unpublished_seconds: 31,
        },
      });
      return reply({ items: [] });
    });
    vi.stubGlobal("fetch", fetcher);
    render(<EnterpriseStudio />);
    await signIn(userEvent.setup());
    const progress = within(await screen.findByRole("region", { name: "Audit checkpoint progress" }));
    expect(progress.getByText("Committed events").nextElementSibling).toHaveTextContent("9");
    expect(progress.getByText("Signed checkpoint through event").nextElementSibling).toHaveTextContent("3");
    expect(progress.getByText("Independent witness confirmed through event").nextElementSibling).toHaveTextContent("3");
    expect(progress.getByText("Archive read verified through event").nextElementSibling).toHaveTextContent("3");
    expect(progress.getByText("Oldest event awaiting publication is 31 seconds old.")).toBeInTheDocument();
  });

  it("uses the selected server session and revokes it on sign-out", async () => {
    const fetcher = vi.fn(async (path: string, options: RequestInit) => {
      if (path === "/v1/browser/session") {
        return reply({
          oidc_enabled: true, preview_token_allowed: false,
          session: { principal, csrf_token: "fixture-csrf" },
        });
      }
      expect(options.credentials).toBe("same-origin");
      const headers = new Headers(options.headers);
      expect(headers.get("Authorization")).toBeNull();
      expect(headers.get("X-Syndra-CSRF")).toBe("fixture-csrf");
      if (path === "/v1/browser/logout") return new Response(null, { status: 204 });
      return reply({ items: [] });
    });
    vi.stubGlobal("fetch", fetcher);
    const user = userEvent.setup();
    render(<EnterpriseStudio />);
    expect(await screen.findByRole("heading", { name: "Command center" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /sign out/i }));
    expect(await screen.findByRole("button", { name: "Sign in with your organization" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Access token")).toBeNull();
    expect(fetcher).toHaveBeenCalledWith("/v1/browser/logout", expect.objectContaining({ method: "POST" }));
    expect(localStorage.length + sessionStorage.length).toBe(0);
  });

  it("renders exact approval inputs and shows authoritative conflicts", async () => {
    const fetcher = vi.fn(async (path: string, options: RequestInit) => {
      if (path === "/v1/browser/session") return reply(browserBootstrap);
      if (path === "/v1/me") return reply(principal);
      if (path === "/v1/actions") return reply({ items: [action] });
      if (path === "/v1/actions/action-1") return reply(action);
      if (path === "/v1/actions/action-1/approvals") {
        expect(JSON.parse(String(options.body))).toEqual({ decision: "approve", reason: "Reviewed revision 4" });
        return reply({ detail: "This action is stale." }, 409);
      }
      return reply({ items: [] });
    });
    vi.stubGlobal("fetch", fetcher);
    window.location.hash = "approvals";
    const user = userEvent.setup();
    render(<EnterpriseStudio />);
    await signIn(user);
    await user.click(await screen.findByRole("button", { name: action.operation }));
    const review = within(screen.getByRole("heading", { name: "Action evidence" }).parentElement!);
    expect(await review.findByText(action.fingerprint)).toBeInTheDocument();
    expect(review.getByLabelText("Arguments")).toHaveTextContent("expected_revision");
    await user.type(review.getByLabelText("Decision reason"), "Reviewed revision 4");
    await user.click(review.getByLabelText(/I reviewed the exact operation/));
    await user.click(review.getByRole("button", { name: "Approve" }));
    expect(await review.findByRole("alert")).toHaveTextContent("This action is stale.");
    expect(screen.queryByText("Approval recorded.")).not.toBeInTheDocument();
  });
});
