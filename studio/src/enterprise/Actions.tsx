import { useState, type FormEvent } from "react";
import { Fingerprint } from "lucide-react";
import { dateLabel, requestPath, type Action, type Client } from "./client";
import { Collection, Empty, Feedback, JsonBlock, SearchRecords, Status } from "./shared";
import { field, searchIncludes, useDetail, useMutation, useRecords } from "./hooks";

type ActionDetailRecord = Action & {
  reconciliation?: { channel: string; available_at: string; processed_at: string | null } | null;
  effect?: { connector_id: string; connector_revision: string; operation_id: string; deadline_at: string } | null;
};
const reconcileRoles = ["owner", "admin", "operator", "security_admin", "service_agent"];
const verifiedWriteOperations = new Set([
  "http.business.invoice.set_status", "git.ref.advance", "kubernetes.deployment.scale", "github.branch.commit_text",
]);

type Mode = "actions" | "approvals" | "verification" | "gateway";
const emptyStates: Record<Mode, string> = {
  actions: "No action records for this organization.",
  approvals: "No actions currently require approval.",
  verification: "No actions with an outcome classification.",
  gateway: "No governed MCP action records.",
};

export function ActionsView({ client, mode, initialAction, role = "" }: {
  client: Client; mode: Mode; initialAction: string; role?: string;
}) {
  const records = useRecords<Action>(client, "/v1/actions");
  const [selected, setSelected] = useState(initialAction);
  const [search, setSearch] = useState("");
  const page = records.data?.filter((action) => {
    if (mode === "approvals") return action.state === "PENDING_APPROVAL";
    if (mode === "verification") return Boolean(action.verification_state)
      || (verifiedWriteOperations.has(action.operation) && action.state === "DISPATCHED");
    if (mode === "gateway") return action.resource.startsWith("mcp:");
    return true;
  }) ?? [];
  const matching = page.filter((action) => searchIncludes(search, [action.id, action.agent_id, action.operation, action.resource, action.decision, action.verification_state, action.state]));

  return <div className="ent-view">
    <div className="ent-controls">
      <SearchRecords label="Filter actions" value={search} onChange={setSearch} />
      {mode === "gateway" && <p className="ent-meta">MCP operations recorded by the enforcement gateway.</p>}
    </div>
    <div className="ent-inspector">
      <section className="ent-panel">
        <h2>{mode === "approvals" ? "Pending operations" : "Recorded operations"}</h2>
        <Collection {...records} data={records.data === null ? null : page} empty={emptyStates[mode]}>
          {!matching.length ? <Empty>No operations match your filter.</Empty> :
            <div className="ent-table-scroll" tabIndex={0} aria-label="Actions table">
              <table><thead><tr><th scope="col">Operation</th><th scope="col">{mode === "verification" ? "Outcome" : "State"}</th></tr></thead>
              <tbody>{matching.map((action) => <tr key={action.id}>
                <td><button type="button" className="ent-item-link" aria-pressed={action.id === selected} onClick={() => setSelected(action.id)}>{action.operation}</button><small>{action.resource}</small></td>
                <td><Status value={mode === "verification" ? action.verification_state ?? action.state : action.state} /></td>
              </tr>)}</tbody></table>
            </div>}
        </Collection>
      </section>
      <section className="ent-panel ent-detail">
        <h2>Action evidence</h2>
        {selected ? <ActionDetail key={selected} client={client} selected={selected} observed={records.updated?.getTime() ?? 0}
          onChange={records.refresh} canReconcile={reconcileRoles.includes(role)} />
          : <Empty>Select an operation to inspect its decision and outcome.</Empty>}
      </section>
    </div>
  </div>;
}

function ActionDetail({ client, selected, observed, onChange, canReconcile }: {
  client: Client; selected: string; observed: number; onChange: () => void; canReconcile: boolean;
}) {
  const [revision, setRevision] = useState(0);
  const detail = useDetail<ActionDetailRecord>(client, requestPath("actions", selected), observed + revision);
  const mutation = useMutation();
  const action = detail?.data;
  const receipt = useDetail<{ sha256: string; receipt: unknown }>(
    client, action?.effect && action.verification_state ? requestPath("actions", selected, "/receipt") : "", observed + revision,
  );
  function reconcile() {
    void mutation.run(async () => {
      await client.mutate(requestPath("actions", selected, "/reconcile"), "POST", undefined);
      onChange();
      setRevision((value) => value + 1);
    }, "Observation requested.");
  }
  function approve(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget, (event.nativeEvent as SubmitEvent).submitter);
    const decision = field(data, "decision");
    if (decision !== "approve" && decision !== "reject") return;
    void mutation.run(async () => {
      await client.mutate(requestPath("actions", selected, "/approvals"), "POST", { decision, reason: field(data, "reason") || undefined });
      onChange();
    }, decision === "approve" ? "Approval recorded." : "Rejection recorded.").finally(() => setRevision(revision + 1));
  }
  if (detail?.error) return <Feedback error={detail.error} />;
  if (!action) return <p className="ent-loading" role="status">Loading action evidence…</p>;
  return <div className="ent-view">
    <div className="ent-detail-head"><h3>{action.operation}</h3><Status value={action.state} /></div>
    <dl className="ent-definitions">
      <dt>Action ID</dt><dd><code>{action.id}</code></dd>
      <dt>Agent</dt><dd><code>{action.agent_id}</code></dd>
      <dt>Target resource</dt><dd>{action.resource}</dd>
      <dt>Policy</dt><dd>Version {action.policy_version ?? "—"} · <Status value={action.decision} /></dd>
      <dt>Outcome</dt><dd>{action.verification_state ? <Status value={action.verification_state} /> : "Outcome pending or unavailable"}</dd>
      <dt>Recorded</dt><dd>{dateLabel(action.created_at)}</dd>
      {action.reconciliation && <>
        <dt>Reconciliation</dt>
        <dd>{action.reconciliation.processed_at ? "Recorded" : "Pending"} ? {action.reconciliation.channel}</dd>
      </>}
      {action.effect && <>
        <dt>Connector</dt><dd>{action.effect.connector_id} · {action.effect.connector_revision}</dd>
        <dt>External operation ID</dt><dd><code>{action.effect.operation_id}</code></dd>
        <dt>Verification deadline</dt><dd>{dateLabel(action.effect.deadline_at)}</dd>
      </>}
    </dl>
    <div className="ent-fingerprint"><Fingerprint size={18} /><span>Operation fingerprint<code>{action.fingerprint}</code></span></div>
    {action.arguments && <details open={action.state === "PENDING_APPROVAL"}><summary>Exact operation inputs</summary><JsonBlock label="Arguments" value={action.arguments} /></details>}
    {action.approvals && <details><summary>Approval history ({action.approvals.length})</summary><JsonBlock label="Approval records" value={action.approvals} /></details>}
    {action.effect && action.state === "DISPATCHED" && canReconcile &&
      <button type="button" disabled={mutation.pending} onClick={reconcile}>Check external outcome</button>}
    {receipt?.error && <Feedback error={receipt.error} />}
    {receipt?.data && <details>
      <summary>Verification receipt</summary>
      <p>SHA-256 <code>{receipt.data.sha256}</code></p>
      <JsonBlock label="Verification receipt" value={receipt.data.receipt} />
    </details>}
    {action.state === "PENDING_APPROVAL" && action.arguments && <form className="ent-form ent-approve" onSubmit={approve}>
      <label>Decision reason<textarea name="reason" maxLength={512} rows={2} /></label>
      <label className="ent-checkbox"><input type="checkbox" required /> I reviewed the exact operation and its fingerprint.</label>
      <div className="ent-actions"><button type="submit" className="ent-primary" name="decision" value="approve" disabled={mutation.pending}>Approve</button><button type="submit" className="ent-danger" name="decision" value="reject" disabled={mutation.pending}>Reject</button></div>
    </form>}
    <Feedback {...mutation} />
  </div>;
}
