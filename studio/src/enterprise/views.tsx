import { useMemo, useState } from "react";
import { Activity, CheckCheck, Cpu, OctagonAlert } from "lucide-react";
import { dateLabel, titleCase, type Action, type Agent, type AuditEvent, type Client } from "./client";
import { Collection, Empty, Feedback, JsonBlock, SearchRecords, Status } from "./shared";
import { searchIncludes, useMutation, useRecords } from "./hooks";

export function Overview({ client, openAction }: { client: Client; openAction: (id: string) => void }) {
  const actions = useRecords<Action>(client, "/v1/actions");
  const agents = useRecords<Agent>(client, "/v1/agents");
  const audit = useRecords<AuditEvent>(client, "/v1/audit");
  const metrics = [
    { label: "Enabled agents", value: agents.data?.filter((agent) => agent.enabled).length, icon: Cpu },
    { label: "Recorded actions", value: actions.data?.length, icon: Activity },
    { label: "Pending approvals", value: actions.data?.filter((action) => action.state === "PENDING_APPROVAL").length, icon: OctagonAlert },
    { label: "Verified successes", value: actions.data?.filter((action) => action.verification_state === "VERIFIED_SUCCESS").length, icon: CheckCheck },
  ];
  const timeline = useMemo(() => {
    const counts = new Map<string, number>();
    for (const event of audit.data ?? []) {
      const date = new Date(event.created_at);
      if (Number.isNaN(date.valueOf())) continue;
      const day = date.toISOString().slice(0, 10);
      counts.set(day, (counts.get(day) ?? 0) + 1);
    }
    return [...counts.entries()].sort(([left], [right]) => left.localeCompare(right)).slice(-12);
  }, [audit.data]);
  const maximum = Math.max(1, ...timeline.map(([, count]) => count));
  return <div className="ent-view">
    <div className="ent-overview-title"><h2>Operations snapshot</h2><span>Counts from fetched records</span></div>
    <div className="ent-metrics">{metrics.map(({ label, value, icon: Icon }) => <article key={label}><div><span>{label}</span><Icon size={19} aria-hidden="true" /></div><strong>{value ?? "—"}</strong></article>)}</div>
    {agents.error && <Feedback error={"Agent registry: " + agents.error} />}
    <div className="ent-two-up">
      <section className="ent-panel ent-traffic">
        <h2>Audit event volume</h2>
        <Collection {...audit} empty="No audit events have been recorded.">
          {timeline.length ? <ul className="ent-volume" aria-label="Fetched audit event counts by date, UTC">
            {timeline.map(([day, count]) => <li key={day}>
              <time dateTime={day}>{day}</time><progress max={maximum} value={count} aria-label={day + " audit volume"} /><strong>{count}</strong>
            </li>)}
          </ul> : <Empty>The fetched events have no readable timestamps.</Empty>}
        </Collection>
      </section>
      <section className="ent-panel">
        <h2>Recent actions</h2>
        <Collection {...actions} empty="No actions have been recorded.">
          <ol className="ent-cards">{actions.data?.slice(0, 7).map((action) => <li key={action.id}>
            <button type="button" className="ent-item-link" onClick={() => openAction(action.id)}>{action.operation}</button>
            <Status value={action.state} /><small>{action.resource}</small>
          </li>)}</ol>
        </Collection>
      </section>
    </div>
  </div>;
}

export function AuditView({ client, role }: { client: Client; role: string }) {
  const records = useRecords<AuditEvent>(client, "/v1/audit");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<number | null>(null);
  const events = records.data?.filter((event) => searchIncludes(search, [String(event.sequence), event.actor_id, event.kind, event.target_id, event.digest])) ?? [];
  const current = records.data?.find((event) => event.sequence === selected);
  const exportRequest = useMutation();
  function exportEvidence() {
    void exportRequest.run(async () => {
      const bundle = await client.get<{ integrity_valid: boolean; events: unknown[] }>("/v1/audit/export");
      const url = URL.createObjectURL(new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = "syndra-audit-evidence.json";
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      if (!bundle.integrity_valid) throw new Error("Evidence downloaded. The server reported an integrity check failure.");
    }, "Audit evidence package downloaded.");
  }
  return <div className="ent-view">
    <div className="ent-controls">
      <SearchRecords label="Filter audit events" value={search} onChange={setSearch} />
      {["owner", "security_admin", "auditor"].includes(role) && <button type="button" disabled={exportRequest.pending} onClick={exportEvidence}>Export audit evidence</button>}
    </div>
    <Feedback {...exportRequest} />
    <div className="ent-inspector">
      <section className="ent-panel">
        <h2>Events</h2>
        <Collection {...records} empty="No audit events have been recorded.">
          {events.length ? <ol className="ent-cards">{events.map((event) => <li key={event.sequence}>
            <button className="ent-item-link" type="button" aria-pressed={selected === event.sequence} onClick={() => setSelected(event.sequence)}>{titleCase(event.kind)}</button>
            <time dateTime={event.created_at}>{dateLabel(event.created_at)}</time><small>{event.actor_id} · #{event.sequence}</small>
          </li>)}</ol> : <Empty>No audit events match your filter.</Empty>}
        </Collection>
      </section>
      <section className="ent-panel ent-detail">
        <h2>Ledger entry</h2>
        {current ? <div className="ent-view">
          <h3>{titleCase(current.kind)}</h3>
          <dl className="ent-definitions"><dt>Sequence</dt><dd>{current.sequence}</dd><dt>Actor</dt><dd>{current.actor_id}</dd><dt>Target</dt><dd>{current.target_id || "—"}</dd><dt>Digest</dt><dd><code>{current.digest}</code></dd><dt>Previous digest</dt><dd><code>{current.previous_digest || "—"}</code></dd></dl>
          <JsonBlock label="Event details" value={current.details} />
        </div> : <Empty>Select a ledger entry to inspect its integrity references.</Empty>}
      </section>
    </div>
  </div>;
}
