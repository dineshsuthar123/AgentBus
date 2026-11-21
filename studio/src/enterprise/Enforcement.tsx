import { useState, type FormEvent } from "react";
import { dateLabel, requestPath, type Client } from "./client";
import { field, useDetail, useMutation, useRecords } from "./hooks";
import { Collection, Feedback, Status } from "./shared";

interface Lockdown {
  enabled: boolean;
  updated_at: string | null;
}

interface Budget {
  id: string;
  project: string | null;
  environment: string | null;
  operation: string | null;
  monthly_limit: number;
  used: number;
  enabled: boolean;
}

export function DispatchControls({ client, role }: { client: Client; role: string }) {
  return <div className="ent-view">
    {["owner", "security_admin"].includes(role) && <LockdownControl client={client} />}
    {["owner", "security_admin", "policy_admin", "auditor"].includes(role) &&
      <BudgetRules client={client} canEdit={role !== "auditor"} />}
    {role === "owner" && <ResourceScopes client={client} />}
    {["owner", "admin", "auditor"].includes(role) && <Subscription client={client} />}
  </div>;
}

function LockdownControl({ client }: { client: Client }) {
  const [version, setVersion] = useState(0);
  const request = useDetail<Lockdown>(client, "/v1/security/lockdown", version);
  const mutation = useMutation();
  const lockdown = request?.data;
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!lockdown) return;
    const form = event.currentTarget;
    const reason = field(new FormData(form), "reason");
    void mutation.run(async () => {
      await client.mutate("/v1/security/lockdown", "PUT", { enabled: !lockdown.enabled, reason });
      form.reset();
      setVersion((value) => value + 1);
    }, lockdown.enabled ? "Dispatch resumed." : "New dispatches blocked.");
  }

  return <section className="ent-panel ent-view">
    <h2>Action lockdown</h2>
    <Feedback {...mutation} error={mutation.error || request?.error} />
    {lockdown && <div className="ent-view">
      <dl className="ent-definitions">
        <dt>New dispatches</dt><dd><Status value={lockdown.enabled ? "Blocked" : "Available"} /></dd>
        <dt>Last change</dt><dd>{dateLabel(lockdown.updated_at)}</dd>
      </dl>
      <form className="ent-form" onSubmit={save}>
        <label>Reason for change<input name="reason" maxLength={500} required /></label>
        <button className={lockdown.enabled ? "ent-primary" : "ent-danger"} type="submit" disabled={mutation.pending}>
          {lockdown.enabled ? "Resume dispatch" : "Block new dispatches"}
        </button>
      </form>
    </div>}
  </section>;
}

function BudgetRules({ client, canEdit }: { client: Client; canEdit: boolean }) {
  const records = useRecords<Budget>(client, "/v1/dispatch-budgets");
  const mutation = useMutation();
  const [selected, setSelected] = useState<Budget | null>(null);
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    void mutation.run(async () => {
      await client.mutate("/v1/dispatch-budgets", "PUT", {
        project: field(data, "project") || null, environment: field(data, "environment") || null,
        operation: field(data, "operation") || null, monthly_limit: Number(field(data, "monthly_limit")),
        enabled: data.has("enabled"),
      });
      records.refresh();
      setSelected(null);
    }, "Dispatch budget saved.");
  }

  return <section className="ent-panel ent-view">
    <h2>Monthly dispatch budgets</h2>
    <Feedback {...mutation} />
    <Collection {...records} empty="No conditional dispatch budgets are configured.">
      <div className="ent-table-scroll" tabIndex={0} aria-label="Dispatch budgets">
        <table><thead><tr><th scope="col">Project</th><th scope="col">Environment</th><th scope="col">Operation</th><th scope="col">Used / limit</th><th scope="col">Status</th>
          {canEdit && <th scope="col">Edit</th>}</tr></thead>
          <tbody>{records.data?.map((item) => <tr key={item.id}>
            <td>{item.project ?? "Any"}</td><td>{item.environment ?? "Any"}</td><td>{item.operation ?? "Any"}</td>
            <td>{item.used.toLocaleString()} / {item.monthly_limit.toLocaleString()}</td><td><Status value={item.enabled ? "Enabled" : "Disabled"} /></td>
            {canEdit && <td><button type="button" onClick={() => setSelected(item)}>Edit rule</button></td>}
          </tr>)}</tbody></table>
      </div>
    </Collection>
    {canEdit && <form className="ent-form" onSubmit={save} key={selected?.id ?? "new"}>
      <h3>{selected ? "Edit limit" : "Add conditional limit"}</h3>
      <p className="ent-meta">Leave a condition blank to match any value. Every matching rule applies.</p>
      <div className="ent-fields">
        <label>Project<input name="project" defaultValue={selected?.project ?? ""} readOnly={Boolean(selected)} maxLength={128} /></label>
        <label>Environment<input name="environment" defaultValue={selected?.environment ?? ""} readOnly={Boolean(selected)} maxLength={128} /></label>
      </div>
      <label>Operation<input name="operation" defaultValue={selected?.operation ?? ""} readOnly={Boolean(selected)} maxLength={160} /></label>
      <label>Monthly limit<input name="monthly_limit" type="number" min={1} max={10000000} defaultValue={selected?.monthly_limit ?? 100} required /></label>
      <label className="ent-checkbox"><input name="enabled" type="checkbox" defaultChecked={selected?.enabled ?? true} /> Enabled</label>
      <div className="ent-actions">
        <button type="submit" className="ent-primary" disabled={mutation.pending}>Save budget</button>
        {selected && <button type="button" onClick={() => setSelected(null)}>Cancel edit</button>}
      </div>
    </form>}
  </section>;
}


interface MemberScope {
  principal_id: string;
  project: string;
  environment: string | null;
}

function ResourceScopes({ client }: { client: Client }) {
  const scopes = useRecords<MemberScope>(client, "/v1/members/resource-scopes");
  const mutation = useMutation();
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void mutation.run(async () => {
      await client.mutate(requestPath("members", field(data, "principal_id"), "/resource-scope"), "PUT", {
        project: field(data, "project"), environment: field(data, "environment") || null,
      });
      scopes.refresh();
      form.reset();
    }, "Project access saved.");
  }

  function clear(member: MemberScope) {
    void mutation.run(async () => {
      await client.mutate(requestPath("members", member.principal_id, "/resource-scope"), "DELETE", undefined);
      scopes.refresh();
    }, "Organization-wide role access restored.");
  }

  return <section className="ent-panel ent-view">
    <h2>Project access</h2>
    <Feedback {...mutation} />
    <Collection {...scopes} empty="No member roles are restricted to project resources.">
      <ol className="ent-cards">{scopes.data?.map((item) => <li key={item.principal_id}>
        <strong>{item.principal_id}</strong><span>{item.project} ? {item.environment ?? "All environments"}</span>
        <button type="button" disabled={mutation.pending} onClick={() => clear(item)}>Restore organization-wide access</button>
      </li>)}</ol>
    </Collection>
    <form className="ent-form" onSubmit={save}>
      <label>Member ID<input name="principal_id" maxLength={128} required /></label>
      <div className="ent-fields">
        <label>Project<input name="project" maxLength={128} required /></label>
        <label>Environment<input name="environment" maxLength={128} /></label>
      </div>
      <button className="ent-primary" type="submit" disabled={mutation.pending}>Save project access</button>
    </form>
  </section>;
}


interface Billing {
  subscription: { plan: string; state: string; entitled: boolean; expires_at: string | null } | null;
  usage: { dispatches: number; registered_agents: number };
  limits: { monthly_dispatches: number | null; registered_agents: number | null };
}

function Subscription({ client }: { client: Client }) {
  const result = useDetail<Billing>(client, "/v1/billing");
  const account = result?.data;
  return <section className="ent-panel ent-view">
    <h2>Subscription and metering</h2>
    <Feedback error={result?.error} />
    {account && <dl className="ent-definitions">
      <dt>Plan</dt><dd>{account.subscription?.plan ?? "Self-managed"}</dd>
      <dt>Status</dt><dd>{account.subscription ? <Status value={account.subscription.state} /> : "Unmanaged"}</dd>
      {account.subscription?.expires_at && <><dt>Expires</dt><dd>{dateLabel(account.subscription.expires_at)}</dd></>}
      <dt>Monthly dispatches</dt><dd>{account.usage.dispatches.toLocaleString()} / {account.limits.monthly_dispatches?.toLocaleString() ?? "Unlimited by plan"}</dd>
      <dt>Registered agents</dt><dd>{account.usage.registered_agents.toLocaleString()} / {account.limits.registered_agents?.toLocaleString() ?? "Unlimited by plan"}</dd>
    </dl>}
  </section>;
}
