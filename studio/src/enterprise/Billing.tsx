import { useState } from "react";
import { requestPath, dateLabel, type Client } from "./client";
import { useDetail, useMutation, useRecords } from "./hooks";
import { Collection, Feedback, Status } from "./shared";

interface Billing {
  subscription: { plan: string; state: string; expires_at: string | null } | null;
  seats: { active_humans: number; limit: number | null };
  usage: { dispatches: number; registered_agents: number };
  limits: { monthly_dispatches: number | null; registered_agents: number | null };
  test_invoices_enabled: boolean;
  stripe_sandbox_enabled?: boolean;
}

interface MonthlyUsage {
  month: string;
  closed: boolean;
  dispatches: number;
}

interface Invoice {
  month: string;
  status: "draft" | "open" | "test_paid" | "void";
  currency: string;
  dispatches: number;
  amount_minor: number;
  test_payment_id: string | null;
}

function usageLimit(count: number, limit: number | null) {
  return count.toLocaleString() + " / " + (limit?.toLocaleString() ?? "Unlimited by plan");
}

function formatAmount(amount: number, currency: string) {
  return new Intl.NumberFormat(undefined, { style: "currency", currency }).format(amount / 100);
}

export function Subscription({ client, canEdit }: { client: Client; canEdit: boolean }) {
  const [selectedMonth, setSelectedMonth] = useState(() => new Date().toISOString().slice(0, 7));
  const period = /^\d{4}-(0[1-9]|1[0-2])$/.test(selectedMonth) ? selectedMonth + "-01" : "";
  const result = useDetail<Billing>(client, "/v1/billing");
  const usage = useDetail<MonthlyUsage>(client, period ? requestPath("billing/usage", period) : "");
  const account = result?.data;
  return <>
    <section className="ent-panel ent-view">
      <h2>Subscription and metering</h2>
      <Feedback error={result?.error} />
      {account && <dl className="ent-definitions">
        <dt>Plan</dt><dd>{account.subscription?.plan ?? "Self-managed"}</dd>
        <dt>Status</dt><dd>{account.subscription ? <Status value={account.subscription.state} /> : "Unmanaged"}</dd>
        {account.subscription?.expires_at && <><dt>Expires</dt><dd>{dateLabel(account.subscription.expires_at)}</dd></>}
        <dt>Monthly dispatches</dt><dd>{usageLimit(account.usage.dispatches, account.limits.monthly_dispatches)}</dd>
        <dt>Registered agents</dt><dd>{usageLimit(account.usage.registered_agents, account.limits.registered_agents)}</dd>
        {account.seats && <><dt>Human seats</dt><dd>{usageLimit(account.seats.active_humans, account.seats.limit)}</dd></>}
      </dl>}
    </section>
    <section className="ent-panel ent-view">
      <h2>Monthly usage report</h2>
      <div className="ent-form">
        <label>Billing month (UTC)<input
          type="month"
          max={new Date().toISOString().slice(0, 7)}
          value={selectedMonth}
          onChange={(event) => setSelectedMonth(event.target.value)}
        /></label>
      </div>
      <Feedback error={usage?.error} />
      {period && !usage && <p className="ent-loading" role="status">Loading monthly usage…</p>}
      {usage?.data && <dl className="ent-definitions">
        <dt>Billing period</dt><dd><Status value={usage.data.closed ? "Closed" : "Open"} /></dd>
        <dt>Dispatch permits granted</dt><dd>{usage.data.dispatches.toLocaleString()}</dd>
      </dl>}
    </section>
    {account?.test_invoices_enabled && <TestInvoices client={client} canEdit={canEdit} usage={usage?.data} />}
    {account?.stripe_sandbox_enabled && <SandboxBilling client={client} period={period} />}
  </>;
}

function SandboxBilling({ client, period }: { client: Client; period: string }) {
  const [revision, setRevision] = useState(0);
  const subscription = useDetail<{ status: string; ended_at: string | null; review_required: boolean }>(
    client, "/v1/billing/stripe-sandbox/subscription", revision,
  );
  const invoice = useDetail<{ amount_minor: number; refunded_minor: number; currency: string; review_required: boolean }>(
    client, period ? requestPath("billing/stripe-sandbox/invoices", period) : "", revision,
  );
  return <section className="ent-panel ent-view">
    <h2>Stripe sandbox</h2>
    <button type="button" onClick={() => setRevision((value) => value + 1)}>Refresh sandbox status</button>
    {(!subscription || (period && !invoice)) && <p role="status">Loading sandbox status</p>}
    <Feedback error={subscription?.error || invoice?.error} />
    <dl className="ent-definitions">
      {subscription?.data && <>
        <dt>Subscription</dt><dd><Status value={subscription.data.status} /></dd>
        {subscription.data.ended_at && <><dt>Ended</dt><dd>{dateLabel(subscription.data.ended_at)}</dd></>}
      </>}
      {invoice?.data && <>
        <dt>Refunded for selected month</dt>
        <dd>{formatAmount(invoice.data.refunded_minor, invoice.data.currency)} of {formatAmount(invoice.data.amount_minor, invoice.data.currency)}</dd>
      </>}
      {(invoice?.data?.review_required || subscription?.data?.review_required) &&
        <><dt>Reconciliation</dt><dd>Some events require operator review.</dd></>}
    </dl>
  </section>;
}

function TestInvoices({ client, canEdit, usage }: { client: Client; canEdit: boolean; usage?: MonthlyUsage }) {
  const records = useRecords<Invoice>(client, "/v1/billing/invoices");
  const [selectedInvoice, setSelectedInvoice] = useState<Invoice | null>(null);
  const mutation = useMutation();
  const entries = selectedInvoice && !records.data?.some((item) => item.month === selectedInvoice.month)
    ? [selectedInvoice, ...(records.data ?? [])] : records.data;
  const alreadyInList = entries?.some((item) => item.month === usage?.month);
  function create() {
    if (!usage?.closed) return;
    void mutation.run(async () => {
      setSelectedInvoice(await client.mutate<Invoice>(requestPath("billing/invoices", usage.month), "PUT", undefined));
      records.refresh();
    }, "Test invoice loaded.");
  }
  function update(invoice: Invoice, operation: "finalize" | "void" | "test-payment") {
    void mutation.run(async () => {
      const isPayment = operation === "test-payment";
      const updated = await client.mutate<Invoice>(
        requestPath("billing/invoices", invoice.month, "/" + operation),
        "POST",
        isPayment ? { provider: "local-test" } : undefined,
        isPayment ? { idempotencyKey: "studio-test-invoice-" + invoice.month } : undefined,
      );
      setSelectedInvoice(updated);
      records.refresh();
    }, { finalize: "Test invoice opened.", void: "Test invoice voided.", "test-payment": "Test payment recorded." }[operation]);
  }
  return <section className="ent-panel ent-view">
    <h2>Test invoices</h2>
    <Feedback {...mutation} />
    {canEdit && usage?.closed && !alreadyInList && <div className="ent-actions">
      <button type="button" className="ent-primary" onClick={create} disabled={mutation.pending}>
        Create test invoice for {usage.month.slice(0, 7)}
      </button>
    </div>}
    <Collection {...records} data={entries} empty="No test invoices have been created.">
      <div className="ent-table-scroll" tabIndex={0} aria-label="Test invoices">
        <table>
          <thead><tr>
            <th scope="col">Month (UTC)</th><th scope="col">Dispatches</th><th scope="col">Test amount</th>
            <th scope="col">Status</th><th scope="col">Test receipt</th>
            {canEdit && <th scope="col">Actions</th>}
          </tr></thead>
          <tbody>{entries?.map((invoice) => <tr key={invoice.month}>
            <th scope="row">{invoice.month.slice(0, 7)}</th>
            <td>{invoice.dispatches.toLocaleString()}</td><td>{formatAmount(invoice.amount_minor, invoice.currency)}</td>
            <td><Status value={invoice.status} /></td>
            <td>{invoice.test_payment_id && <code>{invoice.test_payment_id}</code>}</td>
            {canEdit && <td><div className="ent-actions">
              {invoice.status === "draft" && <button
                type="button" disabled={mutation.pending} onClick={() => update(invoice, "finalize")}
                aria-label={"Finalize " + invoice.month.slice(0, 7)}
              >Finalize</button>}
              {invoice.status === "open" && <button
                type="button" disabled={mutation.pending} onClick={() => update(invoice, "test-payment")}
                aria-label={"Simulate payment " + invoice.month.slice(0, 7)}
              >Simulate payment</button>}
              {(invoice.status === "draft" || invoice.status === "open") && <button
                type="button" disabled={mutation.pending} onClick={() => update(invoice, "void")}
                aria-label={"Void " + invoice.month.slice(0, 7)}
              >Void</button>}
            </div></td>}
          </tr>)}</tbody>
        </table>
      </div>
    </Collection>
  </section>;
}
