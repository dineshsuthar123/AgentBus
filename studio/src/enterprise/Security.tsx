import { useEffect, useRef, useState, type FormEvent } from "react";
import { DispatchControls } from "./Enforcement";
import { DirectoryAdmin } from "./DirectoryAdmin";
import { SiemDelivery } from "./SiemDelivery";
import { dateLabel, describeError, requestPath, RequestError, titleCase, type AuditEvent, type Client, type Principal } from "./client";
import { Collection, Empty, Feedback, Status } from "./shared";
import { field, useDetail, useMutation, useRecords } from "./hooks";

interface Alert {
  id: string;
  agent_id?: string | null;
  action_id?: string | null;
  severity: string;
  rule: string;
  state: string;
  created_at: string;
}
interface Incident {
  id: string;
  title: string;
  state: "OPEN" | "INVESTIGATING" | "RESOLVED";
  assignee_id: string | null;
  updated_at: string;
  timeline?: Pick<AuditEvent, "sequence" | "kind" | "created_at" | "actor_id">[];
  escalation?: Escalation | null;
  action_provenance?: LinkedAction[];
}
interface Escalation {
  alert_id: string;
  incident_id: string;
  escalated_by: string;
  escalated_at: string;
  audit_sequence: number;
  audit_digest: string;
  trace_id: string | null;
}
interface EscalationResult {
  incident: Incident;
  escalation: Escalation;
}
interface LinkedAction {
  action_id: string;
  operation: string;
  policy_version: number;
  fingerprint: string;
  decision: string;
  state: string;
  verification_state: string | null;
  dispatched_at: string | null;
  trace_id: string | null;
}
interface Connector {
  name: string;
  enabled: boolean;
  revision: string;
  tools: { name: string; risk: string; revision: string }[];
  resource_count: number;
  prompt_count: number;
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
  const canRespond = ["owner", "admin", "security_admin", "operator"].includes(role);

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
            {["open", "new"].includes(alert.state.toLowerCase()) && canRespond &&
              <button type="button" className="ent-primary" disabled={mutation.pending} onClick={() => acknowledge(alert.id)}>Acknowledge alert</button>}
          </div>
        </div> : <Empty>Select an alert to inspect its record.</Empty>}
      </section>
    </div>
    {(canRespond || role === "auditor") &&
      <IncidentRecords client={client} canRespond={canRespond} alertId={alert?.id ?? ""} openAction={openAction} />}
    <SiemDelivery client={client} role={role} />
  </div>;
}

function AlertEscalation({ client, alertId, canRespond, onOpen }: {
  client: Client;
  alertId: string;
  canRespond: boolean;
  onOpen: (incidentId: string) => void;
}) {
  const [lookup, setLookup] = useState<{ result: EscalationResult | null; error?: string }>();
  const request = useRef<AbortController | null>(null);
  const [revision, setRevision] = useState(0);
  const mutation = useMutation();

  useEffect(() => {
    const controller = new AbortController();
    request.current = controller;
    void client.get<EscalationResult>(requestPath("security/alerts", alertId, "/escalation"), controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setLookup({ result });
      }).catch((error: unknown) => {
        if (controller.signal.aborted) return;
        const absent = error instanceof RequestError && error.status === 404;
        setLookup({ result: null, error: absent ? undefined : describeError(error) });
      });
    return () => controller.abort();
  }, [client, alertId, revision]);

  function escalate() {
    const active = request.current;
    void mutation.run(async () => {
      const result = await client.mutate<EscalationResult>(
        requestPath("security/alerts", alertId, "/escalate"), "POST", {},
      );
      if (active?.signal.aborted) return;
      setLookup({ result });
      onOpen(result.incident.id);
    }, "Escalation case linked.");
  }

  if (!lookup) return <p className="ent-loading" role="status">Checking alert escalation.</p>;
  if (lookup.error) return <div className="ent-view">
    <Feedback error={lookup.error} />
    <button type="button" onClick={() => {
      setLookup(undefined);
      setRevision((value) => value + 1);
    }}>Retry escalation lookup</button>
  </div>;
  const incident = lookup.result?.incident;
  return <div className="ent-view">
    <Feedback {...mutation} />
    {incident ? <button type="button" onClick={() => onOpen(incident.id)}>Open escalation case</button>
      : canRespond ? <button type="button" disabled={mutation.pending} onClick={escalate}>Escalate to incident</button>
        : <p className="ent-meta">This alert has no escalation case.</p>}
  </div>;
}

function IncidentRecords({ client, canRespond, alertId, openAction }: {
  client: Client;
  canRespond: boolean;
  alertId: string;
  openAction: (id: string) => void;
}) {
  const incidents = useRecords<Incident>(client, "/v1/security/incidents");
  const [selected, setSelected] = useState("");
  const detail = useDetail<Incident>(client, selected ? requestPath("security/incidents", selected) : "", incidents.updated?.getTime());
  const mutation = useMutation();
  const incident = detail?.data;

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void mutation.run(async () => {
      const item = await client.mutate<Incident>("/v1/security/incidents", "POST", {
        title: field(data, "title"), alerts: alertId ? [alertId] : [],
      });
      setSelected(item.id);
      form.reset();
      incidents.refresh();
    }, "Incident opened.");
  }

  function update(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!incident) return;
    const data = new FormData(event.currentTarget);
    void mutation.run(async () => {
      await client.mutate(requestPath("security/incidents", incident.id), "PATCH", {
        state: field(data, "state"), assignee_id: field(data, "assignee") || null,
      });
      incidents.refresh();
    }, "Incident updated.");
  }

  return <section className="ent-panel ent-view">
    <h2>Incident cases</h2>
    <Feedback {...mutation} error={mutation.error || detail?.error} />
    {alertId && <AlertEscalation key={alertId} client={client} alertId={alertId} canRespond={canRespond}
      onOpen={(incidentId) => { setSelected(incidentId); incidents.refresh(); }} />}
    <div className="ent-two-up">
      <div className="ent-view">
        <Collection {...incidents} empty="No incident cases are recorded.">
          <ol className="ent-cards">{incidents.data?.map((item) => <li key={item.id}>
            <button type="button" className="ent-item-link" aria-pressed={item.id === selected} onClick={() => setSelected(item.id)}>{item.title}</button>
            <Status value={item.state} /><small>{dateLabel(item.updated_at)}</small>
          </li>)}</ol>
        </Collection>
        {canRespond && <form className="ent-form" onSubmit={create}>
          <label>New incident title<input name="title" maxLength={160} required /></label>
          {alertId && <p className="ent-meta">The selected alert will be linked to the new incident.</p>}
          <button type="submit" disabled={mutation.pending}>Open incident</button>
        </form>}
      </div>
      <div className="ent-view">
        {incident ? <>
          <h3>{incident.title}</h3>
          <dl className="ent-definitions"><dt>Status</dt><dd><Status value={incident.state} /></dd><dt>Assignee</dt><dd>{incident.assignee_id ?? "Unassigned"}</dd></dl>
          {canRespond && <form className="ent-form" onSubmit={update} key={incident.id + incident.updated_at}>
            <label>Status<select name="state" defaultValue={incident.state}>
              <option value="OPEN">Open</option><option value="INVESTIGATING">Investigating</option><option value="RESOLVED">Resolved</option>
            </select></label>
            <label>Responder principal ID<input name="assignee" defaultValue={incident.assignee_id ?? ""} maxLength={128} /></label>
            <button type="submit" disabled={mutation.pending}>Save incident</button>
          </form>}
          {incident.escalation && <dl className="ent-definitions">
            <dt>Escalated from alert</dt><dd><code>{incident.escalation.alert_id}</code></dd>
            <dt>Escalated by</dt><dd>{incident.escalation.escalated_by}</dd>
            <dt>Escalated at</dt><dd>{dateLabel(incident.escalation.escalated_at)}</dd>
            <dt>Escalation audit sequence</dt><dd>{incident.escalation.audit_sequence}</dd>
            <dt>Escalation audit digest</dt><dd><code>{incident.escalation.audit_digest}</code></dd>
            {incident.escalation.trace_id && <><dt>Escalation trace</dt><dd><code>{incident.escalation.trace_id}</code></dd></>}
          </dl>}
          <h3>Incident timeline</h3>
          {incident.timeline?.length ? <ol className="ent-cards">{incident.timeline.map((event) => <li key={event.sequence}>
            <span>{titleCase(event.kind)}</span><small>{dateLabel(event.created_at)}</small><small>{event.actor_id}</small>
          </li>)}</ol> : <Empty>No linked audit entries.</Empty>}
          {!!incident.action_provenance?.length && <>
            <h3>Action provenance</h3>
            {incident.action_provenance.map((record) => <div className="ent-view" key={record.action_id}>
              <button type="button" className="ent-item-link" onClick={() => openAction(record.action_id)}>
                {record.operation}
              </button>
              <dl className="ent-definitions">
                <dt>Action ID</dt><dd><code>{record.action_id}</code></dd>
                <dt>Policy version</dt><dd>{record.policy_version}</dd>
                <dt>Decision</dt><dd><Status value={record.decision} /></dd>
                <dt>Action state</dt><dd><Status value={record.state} /></dd>
                <dt>Fingerprint</dt><dd><code>{record.fingerprint}</code></dd>
                {record.verification_state && <><dt>Verification</dt><dd><Status value={record.verification_state} /></dd></>}
                {record.dispatched_at && <><dt>Dispatched</dt><dd>{dateLabel(record.dispatched_at)}</dd></>}
                {record.trace_id && <><dt>Dispatch trace</dt><dd><code>{record.trace_id}</code></dd></>}
              </dl>
            </div>)}
          </>}
        </> : <Empty>Select an incident to inspect its timeline.</Empty>}
      </div>
    </div>
  </section>;
}

export function GatewayInventory({ client }: { client: Client }) {
  const catalog = useRecords<Connector>(client, "/v1/gateway/connectors");
  return <section className="ent-panel">
    <h2>Reviewed MCP connectors</h2>
    <Collection {...catalog} empty="No MCP connectors are registered for this organization.">
      <div className="ent-view">{catalog.data?.map((item) => <details key={item.name}>
        <summary>{item.name} ? {item.enabled ? "Enabled" : "Disabled"}</summary>
        <p className="ent-meta">Revision {item.revision} ? {item.resource_count} resources ? {item.prompt_count} prompts</p>
        {item.tools.length ? <ul>{item.tools.map((tool) => <li key={tool.name}>
          <code>{tool.name}</code> ? <Status value={tool.risk} /> ? Revision {tool.revision}
        </li>)}</ul> : <Empty>No tools in this connector.</Empty>}
      </details>)}</div>
    </Collection>
  </section>;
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
    {["owner", "security_admin"].includes(principal.role) && <DirectoryAdmin client={client} />}
    <DispatchControls client={client} role={principal.role} />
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
