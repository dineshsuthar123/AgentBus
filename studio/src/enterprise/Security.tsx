import { useState } from "react";
import { dateLabel, requestPath, type Client, type Principal } from "./client";
import { Collection, Empty, Feedback, Status } from "./shared";
import { useDetail, useMutation, useRecords } from "./hooks";

interface Alert {
  id: string;
  agent_id?: string | null;
  action_id?: string | null;
  severity: string;
  rule: string;
  state: string;
  created_at: string;
}
interface Member {
  id: string;
  role: string;
  enabled: boolean;
  created_at: string;
}
interface Usage {
  month: string;
  actions: number;
  monthly_action_limit: number | null;
}

export function Investigations({ client, role, openAction }: { client: Client; role: string; openAction: (id: string) => void }) {
  const records = useRecords<Alert>(client, "/v1/security/alerts");
  const [selected, setSelected] = useState("");
  const mutation = useMutation();
  const alert = records.data?.find((item) => item.id === selected);

  function acknowledge(id: string) {
    void mutation.run(async () => {
      await client.mutate(requestPath("security/alerts", id, "/acknowledge"), "POST", {});
      records.refresh();
    }, "Alert acknowledged.");
  }

  return <div className="ent-view">
    <Feedback {...mutation} />
    <div className="ent-inspector">
      <section className="ent-panel">
        <h2>Security alerts</h2>
        <Collection {...records} empty="No security alerts are recorded.">
          <ol className="ent-cards">{records.data?.map((item) => <li key={item.id}>
            <button type="button" className="ent-item-link" aria-pressed={item.id === selected} onClick={() => setSelected(item.id)}>{item.rule}</button>
            <Status value={item.severity} /><small>{dateLabel(item.created_at)}</small>
          </li>)}</ol>
        </Collection>
      </section>
      <section className="ent-panel ent-detail">
        <h2>Alert record</h2>
        {alert ? <div className="ent-view">
          <h3>{alert.rule}</h3>
          <dl className="ent-definitions"><dt>Alert</dt><dd><code>{alert.id}</code></dd><dt>Severity</dt><dd><Status value={alert.severity} /></dd><dt>State</dt><dd><Status value={alert.state} /></dd><dt>Agent</dt><dd>{alert.agent_id ?? "—"}</dd><dt>Recorded</dt><dd>{dateLabel(alert.created_at)}</dd></dl>
          <div className="ent-actions">
            {alert.action_id && <button type="button" onClick={() => openAction(alert.action_id!)}>Inspect action</button>}
            {["open", "new"].includes(alert.state.toLowerCase()) && ["owner", "admin", "security_admin", "operator"].includes(role) &&
              <button type="button" className="ent-primary" disabled={mutation.pending} onClick={() => acknowledge(alert.id)}>Acknowledge alert</button>}
          </div>
        </div> : <Empty>Select an alert to inspect its record.</Empty>}
      </section>
    </div>
  </div>;
}

export function Organization({ client, principal }: { client: Client; principal: Principal }) {
  const usage = useDetail<Usage>(client, "/v1/usage");
  return <div className="ent-view">
    <div className="ent-two-up">
      <section className="ent-panel">
        <h2>Current identity</h2>
        <dl className="ent-definitions"><dt>Organization</dt><dd>{principal.tenant_id}</dd><dt>Principal</dt><dd>{principal.id}</dd><dt>Role</dt><dd>{principal.role}</dd>{principal.agent_id && <><dt>Bound agent</dt><dd>{principal.agent_id}</dd></>}</dl>
      </section>
      {principal.role !== "service_agent" && <section className="ent-panel">
        <h2>Monthly action usage</h2>
        {usage?.error ? <Feedback error={usage.error} /> : usage?.data ?
          <dl className="ent-definitions"><dt>Month</dt><dd>{usage.data.month}</dd><dt>Recorded actions</dt><dd>{usage.data.actions.toLocaleString()}</dd><dt>Monthly limit</dt><dd>{usage.data.monthly_action_limit?.toLocaleString() ?? "—"}</dd></dl> :
          <p className="ent-loading" role="status">Loading usage…</p>}
      </section>}
    </div>
    {["owner", "admin", "security_admin", "auditor"].includes(principal.role) && <Members client={client} />}
  </div>;
}

function Members({ client }: { client: Client }) {
  const records = useRecords<Member>(client, "/v1/members");
  return <section className="ent-panel">
    <h2>Organization members</h2>
    <Collection {...records} empty="No members are recorded.">
      <div className="ent-table-scroll" tabIndex={0} aria-label="Organization members table">
        <table><thead><tr><th scope="col">Principal</th><th scope="col">Role</th><th scope="col">Status</th></tr></thead>
        <tbody>{records.data?.map(({ id, role, enabled }) => <tr key={id}><td>{id}</td><td>{role}</td><td><Status value={enabled ? "enabled" : "disabled"} /></td></tr>)}</tbody></table>
      </div>
    </Collection>
  </section>;
}
