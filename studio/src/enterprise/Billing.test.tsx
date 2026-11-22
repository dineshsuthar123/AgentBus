import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { Subscription } from "./Billing";
import { createClient } from "./client";

const selectedPeriod = "2020-02-01";
const invoicePath = "/v1/billing/invoices/" + selectedPeriod;

function billingFixture(preview: boolean) {
  type Options = RequestInit | undefined;
  const invoice = {
    month: selectedPeriod, status: "draft", currency: "USD",
    dispatches: 7, amount_minor: 14, test_payment_id: null as string | null,
  };
  let drafted = false;
  let rejectFirstPayment = true;
  const requests = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, options: Options) => {
    const path = String(input);
    const method = options?.method;
    if (path === "/v1/billing") {
      return Response.json({
        subscription: { plan: "evaluation", state: "active", expires_at: null },
        seats: { active_humans: 3, limit: 5 },
        usage: { dispatches: 11, registered_agents: 1 },
        limits: { monthly_dispatches: 1000, registered_agents: 10 },
        test_invoices_enabled: preview,
      });
    }
    if (path.startsWith("/v1/billing/usage/")) {
      const month = path.split("/").at(-1);
      return Response.json({ month, closed: month === selectedPeriod, dispatches: month === selectedPeriod ? 7 : 11 });
    }
    if (path === "/v1/billing/invoices" && preview) return Response.json({ items: drafted ? [invoice] : [] });
    if (path === invoicePath && method === "PUT") {
      drafted = true;
      return Response.json(invoice, { status: 201 });
    }
    if (path === invoicePath + "/finalize" && method === "POST") {
      invoice.status = "open";
      return Response.json(invoice);
    }
    if (path === invoicePath + "/test-payment" && method === "POST") {
      if (rejectFirstPayment) {
        rejectFirstPayment = false;
        return Response.json({ detail: "Test interruption" }, { status: 503 });
      }
      invoice.status = "test_paid";
      invoice.test_payment_id = "test_local_receipt";
      return Response.json(invoice);
    }
    return Response.json({ detail: "Unexpected request" }, { status: 500 });
  });
  return { requests, client: createClient({ csrfToken: "test-csrf" }) };
}

describe("Enterprise subscription and local invoices", () => {
  it("shows seat usage and requests a selected UTC month without opening production invoice paths", async () => {
    const { client, requests } = billingFixture(false);
    render(<Subscription client={client} canEdit />);
    expect(await screen.findByText("3 / 5")).toBeVisible();
    fireEvent.change(screen.getByLabelText("Billing month (UTC)"), { target: { value: "2020-02" } });
    expect(await screen.findByText("7")).toBeVisible();
    expect(screen.getByText("Closed")).toBeVisible();
    expect(screen.queryByRole("heading", { name: "Test invoices" })).not.toBeInTheDocument();
    expect(requests.mock.calls.every(([input]) => !String(input).includes("/invoices"))).toBe(true);
  });

  it("allows an owner to open a test invoice and retry its interrupted payment with the same idempotency key", async () => {
    const { client, requests } = billingFixture(true);
    render(<Subscription client={client} canEdit />);
    fireEvent.change(screen.getByLabelText("Billing month (UTC)"), { target: { value: "2020-02" } });
    await userEvent.click(await screen.findByRole("button", { name: "Create test invoice for 2020-02" }));
    const table = await screen.findByRole("table");
    const testAmount = new Intl.NumberFormat(undefined, { style: "currency", currency: "USD" }).format(0.14);
    expect(within(table).getByText(testAmount)).toBeVisible();
    await userEvent.click(within(table).getByRole("button", { name: "Finalize 2020-02" }));
    const simulate = await screen.findByRole("button", { name: "Simulate payment 2020-02" });
    await userEvent.click(simulate);
    expect(await screen.findByRole("alert")).toHaveTextContent("Test interruption");
    await userEvent.click(simulate);
    expect(await screen.findByText("test_local_receipt")).toBeVisible();
    expect(within(table).getByText("Test paid")).toBeVisible();
    expect(within(table).queryByRole("button", { name: /Void|Simulate payment/ })).not.toBeInTheDocument();
    const payments = requests.mock.calls.filter(([input]) => input === invoicePath + "/test-payment");
    expect(payments).toHaveLength(2);
    for (const [, options] of payments) {
      const headers = new Headers(options?.headers);
      expect(headers.get("Idempotency-Key")).toBe("studio-test-invoice-2020-02-01");
      expect(headers.get("X-Syndra-CSRF")).toBe("test-csrf");
      expect(options?.credentials).toBe("same-origin");
      expect(options?.body).toBe(JSON.stringify({ provider: "local-test" }));
    }
  });

  it("keeps preview invoice controls read-only for organization readers", async () => {
    const { client, requests } = billingFixture(true);
    render(<Subscription client={client} canEdit={false} />);
    fireEvent.change(screen.getByLabelText("Billing month (UTC)"), { target: { value: "2020-02" } });
    await waitFor(() => expect(screen.getByText("7")).toBeVisible());
    expect(await screen.findByText("No test invoices have been created.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /Create test invoice/ })).not.toBeInTheDocument();
    expect(requests.mock.calls.every(([, options]) => options?.method === "GET")).toBe(true);
  });
});
