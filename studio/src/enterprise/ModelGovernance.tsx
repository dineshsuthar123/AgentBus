import { useState, type FormEvent } from "react";
import { dateLabel, requestPath, titleCase, type Client, type Principal } from "./client";
import { field, useDetail, useMutation, useRecords } from "./hooks";
import { canViewModelGovernance, modelAdminReadRoles, modelReconcileRoles } from "./modelAccess";
import { Collection, Empty, Feedback, Status } from "./shared";

const base = "/v1/models";
const pageSize = 50;
const states = ["reserved", "dispatched", "uncertain", "settled", "cancelled", "expired"] as const;
type RequestState = typeof states[number];

interface Policy {
  revision: number;
  enabled: boolean;
  max_input_tokens: number;
  max_output_tokens: number;
  input_nano_usd: number;
  output_nano_usd: number;
}

interface CatalogEntry {
  model_id: string;
  provider: string;
  enabled: boolean;
  policy: Policy | null;
  last_outcome: { outcome_code: string; updated_at: string } | null;
}

interface BudgetStatus {
  budget: { revision: number; monthly_tokens: number; monthly_nano_usd: number } | null;
  usage: { month: string; held_tokens: number; held_nano_usd: number; used_tokens: number; used_nano_usd: number } | null;
}

interface ModelRequest {
  id: string;
  agent_id: string;
  project: string;
  environment: string;
  model_id: string;
  price_revision: number;
  reserved_tokens: number;
  reserved_nano_usd: number;
  state: RequestState;
  cancel_requested: boolean;
  input_tokens: number | null;
  output_tokens: number | null;
  actual_nano_usd: number | null;
  usage_source: string | null;
  outcome_code: string | null;
  evidence_digest: string | null;
  updated_at: string;
}

const currency = new Intl.NumberFormat("en", { style: "currency", currency: "USD", maximumFractionDigits: 9 });
const dollars = (nano: number) => currency.format(nano / 1_000_000_000);

export function ModelGovernance({ client, principal }: { client: Client; principal: Principal }) {
  if (!canViewModelGovernance(principal)) return null;
  return <Governance client={client} role={principal.role} />;
}

function Governance({ client, role }: { client: Client; role: string }) {
  const adminView = modelAdminReadRoles.includes(role);
  const canConfigure = adminView && role !== "auditor";
  const canReconcile = modelReconcileRoles.includes(role);
  const [revision, setRevision] = useState(0);
  const refresh = () => setRevision((value) => value + 1);
  return <div className="ent-view">
    {adminView && <>
      <BudgetPanel client={client} canConfigure={canConfigure} revision={revision} refresh={refresh} />
      <Catalog client={client} canConfigure={canConfigure} />
    </>}
    <Requests client={client} canCancel={canReconcile || role === "service_agent"} canReconcile={canReconcile}
      revision={revision} refresh={refresh} />
  </div>;
}

function BudgetPanel({ client, canConfigure, revision, refresh }: {
  client: Client; canConfigure: boolean; revision: number; refresh: () => void;
}) {
  const detail = useDetail<BudgetStatus>(client, base + "/budget", revision);
  const info = detail?.data;
  const mutation = useMutation();

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!info || !canConfigure) return;
    const data = new FormData(event.currentTarget);
    void mutation.run(async () => {
      await client.mutate(base + "/budget", "PUT", {
        expected_revision: info.budget?.revision ?? 0,
        monthly_tokens: Number(field(data, "tokens")),
        monthly_nano_usd: Number(field(data, "price")),
      });
      refresh();
    }, "Model budget saved.");
  }

  return <section className="ent-panel ent-view" aria-labelledby="model-budget">
    <h2 id="model-budget">Organization model budget</h2>
    <div className="ent-actions"><button type="button" onClick={refresh}>Refresh budget</button></div>
    <Feedback {...mutation} />
    {detail?.error ? <Feedback error={detail.error} /> : !info ? <p role="status">Loading budget…</p> : <>
      {info.budget
        ? <p>Monthly ceiling of {info.budget.monthly_tokens.toLocaleString()} tokens and {dollars(info.budget.monthly_nano_usd)}.</p>
        : <Empty>No model budget is configured.</Empty>}
      {info.usage ? <dl className="ent-definitions">
        <dt>Billing month</dt><dd>{info.usage.month.slice(0, 7)} UTC</dd>
        <dt>Used</dt><dd>{info.usage.used_tokens.toLocaleString()} tokens · {dollars(info.usage.used_nano_usd)}</dd>
        <dt>Held</dt><dd>{info.usage.held_tokens.toLocaleString()} tokens · {dollars(info.usage.held_nano_usd)}</dd>
      </dl> : <p>No usage this month.</p>}
      {canConfigure && <form className="ent-form" onSubmit={save} key={info.budget?.revision ?? 0}>
        <label>Monthly token limit<input required name="tokens" type="number" min={1} max={1_000_000_000_000}
          defaultValue={info.budget?.monthly_tokens} /></label>
        <label>Monthly limit in nano USD<input required name="price" type="number" min={0} max={9_000_000_000_000_000}
          defaultValue={info.budget?.monthly_nano_usd} /></label>
        <button className="ent-primary" type="submit" disabled={mutation.pending}>Save budget</button>
      </form>}
    </>}
  </section>;
}

function Catalog({ client, canConfigure }: { client: Client; canConfigure: boolean }) {
  const models = useRecords<CatalogEntry>(client, base + "/catalog");
  const [selected, setSelected] = useState("");
  const model = models.data?.find(({ model_id }) => model_id === selected) ?? models.data?.[0];
  const mutation = useMutation();

  function publish(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!model || !canConfigure) return;
    const data = new FormData(event.currentTarget);
    void mutation.run(async () => {
      await client.mutate(requestPath("models/policies", model.model_id), "PUT", {
        expected_revision: model.policy?.revision ?? 0, enabled: data.has("enabled"),
        max_input_tokens: Number(field(data, "input")), max_output_tokens: Number(field(data, "output")),
        input_nano_usd: Number(field(data, "inputPrice")), output_nano_usd: Number(field(data, "outputPrice")),
      });
      models.refresh();
    }, "Model policy published.");
  }

  return <section className="ent-panel ent-view" aria-labelledby="model-catalog">
    <h2 id="model-catalog">Model provider catalog</h2>
    <Feedback {...mutation} />
    <Collection {...models} empty="No deployment model bindings are configured for this organization.">
      {model && <>
        <label className="ent-filter">Model<select value={model.model_id} onChange={(event) => setSelected(event.currentTarget.value)}>
          {models.data?.map(({ model_id }) => <option key={model_id} value={model_id}>{model_id}</option>)}
        </select></label>
        <div className="ent-actions"><Status value={model.enabled ? "enabled" : "unavailable"} />{titleCase(model.provider)}</div>
        {model.policy && <dl className="ent-definitions">
          <dt>Price revision</dt><dd>{model.policy.revision}</dd>
          <dt>Input</dt><dd>{model.policy.max_input_tokens} tokens · {model.policy.input_nano_usd} nano USD per token</dd>
          <dt>Output</dt><dd>{model.policy.max_output_tokens} tokens · {model.policy.output_nano_usd} nano USD per token</dd>
        </dl>}
        {model.last_outcome && <p>Latest recorded outcome {titleCase(model.last_outcome.outcome_code)} at {dateLabel(model.last_outcome.updated_at)}.</p>}
        {canConfigure && <form className="ent-form" key={model.model_id + "/" + (model.policy?.revision ?? 0)} onSubmit={publish}>
          <label><input type="checkbox" name="enabled" defaultChecked={model.policy?.enabled ?? false} /> Allow reservations</label>
          <label>Input token ceiling<input required name="input" type="number" min={64} max={65536}
            defaultValue={model.policy?.max_input_tokens ?? 4096} /></label>
          <label>Output token ceiling<input required name="output" type="number" min={1} max={16384}
            defaultValue={model.policy?.max_output_tokens ?? 1024} /></label>
          <label>Input price in nano USD per token<input required name="inputPrice" type="number" min={0} max={10_000_000}
            defaultValue={model.policy?.input_nano_usd} /></label>
          <label>Output price in nano USD per token<input required name="outputPrice" type="number" min={0} max={10_000_000}
            defaultValue={model.policy?.output_nano_usd} /></label>
          <button className="ent-primary" type="submit" disabled={mutation.pending}>Publish model policy</button>
        </form>}
      </>}
    </Collection>
  </section>;
}

function Requests({ client, canCancel, canReconcile, revision, refresh }: {
  client: Client; canCancel: boolean; canReconcile: boolean; revision: number; refresh: () => void;
}) {
  const [state, setState] = useState<RequestState | "">("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState("");
  const params = new URLSearchParams({ limit: String(pageSize), offset: String(offset) });
  if (state) params.set("state", state);
  const listing = useDetail<{ items: ModelRequest[] }>(client, base + "/requests?" + params, revision);
  const detail = useDetail<ModelRequest>(client, selected ? requestPath("models/requests", selected) : "", revision);
  const page = listing?.data;

  return <section className="ent-panel ent-view" aria-labelledby="model-requests">
    <h2 id="model-requests">Model requests</h2>
    <div className="ent-actions">
      <label className="ent-filter">Request status<select value={state} onChange={(event) => {
        setState(event.currentTarget.value as RequestState | ""); setOffset(0); setSelected("");
      }}>
        <option value="">All statuses</option>
        {states.map((item) => <option key={item} value={item}>{titleCase(item)}</option>)}
      </select></label>
      <button type="button" onClick={refresh}>Refresh requests</button>
    </div>
    {listing?.error ? <Feedback error={listing.error} /> : !page ? <p role="status">Loading model requests…</p> :
      page.items.length ? <div className="ent-table-scroll" tabIndex={0} aria-label="Model request history"><table>
        <thead><tr><th scope="col">Request</th><th scope="col">Model</th><th scope="col">Status</th>
          <th scope="col">Reserved</th><th scope="col">Updated</th></tr></thead>
        <tbody>{page.items.map((item) => <tr key={item.id}>
          <td><button type="button" onClick={() => setSelected(item.id)} aria-pressed={item.id === selected}>{item.id}</button></td>
          <td>{item.model_id}</td><td><Status value={item.state} /></td><td>{dollars(item.reserved_nano_usd)}</td>
          <td>{dateLabel(item.updated_at)}</td>
        </tr>)}</tbody>
      </table></div> : <Empty>No model requests match this view.</Empty>}
    <div className="ent-actions">
      {offset > 0 && <button type="button" onClick={() => setOffset(offset - pageSize)}>Previous page</button>}
      {page?.items.length === pageSize && offset < 10_000 && <button type="button" onClick={() => setOffset(offset + pageSize)}>Next page</button>}
    </div>
    {detail?.error && <Feedback error={detail.error} />}
    {selected && !detail && <p role="status">Loading request…</p>}
    {detail?.data && <RequestDetail key={detail.data.id} item={detail.data} client={client}
      canCancel={canCancel} canReconcile={canReconcile} refresh={refresh} />}
  </section>;
}

function RequestDetail({ item, client, canCancel, canReconcile, refresh }: {
  item: ModelRequest; client: Client; canCancel: boolean; canReconcile: boolean; refresh: () => void;
}) {
  const mutation = useMutation();
  const [outcome, setOutcome] = useState("");

  function change(operation: "cancel" | "reconcile", data?: unknown) {
    const message = operation === "cancel" ? "Cancellation recorded." : "Provider usage reconciliation recorded.";
    void mutation.run(async () => {
      await client.mutate(requestPath("models/requests", item.id, "/" + operation), "POST", data);
      refresh();
    }, message);
  }

  function reconcile(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    change("reconcile", {
      outcome, input_tokens: Number(field(form, "input")), output_tokens: Number(field(form, "output")),
      evidence_reference: field(form, "evidence"),
    });
  }

  return <section className="ent-view" aria-labelledby="model-request-detail">
    <h3 id="model-request-detail">Request accounting</h3>
    <Feedback {...mutation} />
    <dl className="ent-definitions">
      <dt>Agent</dt><dd>{item.agent_id} · {item.project} / {item.environment}</dd>
      <dt>Status</dt><dd><Status value={item.state} />{item.cancel_requested && " · Cancellation requested"}</dd>
      <dt>Price revision</dt><dd>{item.price_revision}</dd>
      <dt>Reservation</dt><dd>{item.reserved_tokens.toLocaleString()} tokens · {dollars(item.reserved_nano_usd)}</dd>
      {item.actual_nano_usd !== null && <>
        <dt>Recorded usage</dt><dd>{item.input_tokens} input · {item.output_tokens} output · {dollars(item.actual_nano_usd)}</dd>
        <dt>Usage source</dt><dd>{titleCase(item.usage_source ?? "")}</dd>
      </>}
      {item.outcome_code && <><dt>Outcome</dt><dd>{titleCase(item.outcome_code)}</dd></>}
      {item.evidence_digest && <><dt>Evidence digest</dt><dd><code>{item.evidence_digest}</code></dd></>}
    </dl>
    {item.state === "uncertain" && <p>The provider outcome is uncertain. Its reservation stays held until reconciliation.</p>}
    {canCancel && !item.cancel_requested && ["reserved", "dispatched"].includes(item.state) &&
      <button type="button" onClick={() => change("cancel")} disabled={mutation.pending}>Request cancellation</button>}
    {canReconcile && item.state === "uncertain" && <form className="ent-form" onSubmit={reconcile}>
      <label>Provider outcome<select required value={outcome} onChange={(event) => setOutcome(event.currentTarget.value)}>
        <option value="">Select an outcome</option><option value="accepted">Accepted</option><option value="not_accepted">Confirmed unaccepted</option>
      </select></label>
      {outcome === "accepted" && <>
        <label>Observed input tokens<input required name="input" type="number" min={0} max={1_000_000} /></label>
        <label>Observed output tokens<input required name="output" type="number" min={0} max={1_000_000} /></label>
      </>}
      <label>Provider evidence reference<input required name="evidence" maxLength={160} /></label>
      <button type="submit" className="ent-primary" disabled={mutation.pending}>Record reconciliation</button>
    </form>}
  </section>;
}
