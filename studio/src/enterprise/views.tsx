import { useMemo, useState } from "react";
import { Activity, CheckCheck, Cpu, OctagonAlert } from "lucide-react";
import { AuditAdministration } from "./AuditAdministration";
import { dateLabel, titleCase, type Action, type AuditEvent, type Client } from "./client";
import { Collection, Empty, Feedback, JsonBlock, SearchRecords, Status } from "./shared";
import { searchIncludes, useDetail, useMutation, useRecords } from "./hooks";

interface Summary {
  window_hours: number;
  agents: { total: number; enabled: number };
  actions: { decision: string; state: string; verification_state: string | null; count: number }[];
  open_alerts: number;
  audit_checkpoint?: {
    committed_size: number;
    indexed_size: number;
    published_size: number;
    signature_confirmed_size?: number;
    witness_read_confirmed_size?: number;
    archive_read_confirmed_size?: number;
    oldest_unpublished_seconds: number | null;
  };
}

export function Overview({ client, openAction }: { client: Client; openAction: (id: string) => void }) {
  const actions = useRecords<Action>(client, "/v1/actions");
  const summary = useDetail<Summary>(client, "/v1/observability/summary", actions.updated?.getTime());
  const records = summary?.data?.actions;
  const checkpoint = summary?.data?.audit_checkpoint;
  const audit = useRecords<AuditEvent>(client, "/v1/audit");
  const metrics = [
    { label: "Enabled agents", value: summary?.data?.agents?.enabled, icon: Cpu },
    { label: "Recorded actions", value: records?.reduce((total, item) => total + item.count, 0), icon: Activity },
    { label: "Pending approvals", value: records?.filter((item) => item.state === "PENDING_APPROVAL").reduce((total, item) => total + item.count, 0), icon: OctagonAlert },
    { label: "Verified successes", value: records?.filter((item) => item.verification_state === "VERIFIED_SUCCESS").reduce((total, item) => total + item.count, 0), icon: CheckCheck },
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
    <div className="ent-overview-title"><h2>Operations snapshot</h2><span>Action activity over the past 24 hours</span></div>
    <div className="ent-metrics">{metrics.map(({ label, value, icon: Icon }) => <article key={label}><div><span>{label}</span><Icon size={19} aria-hidden="true" /></div><strong>{value ?? "—"}</strong></article>)}</div>
    {summary?.error && <Feedback error={summary.error} />}
    {checkpoint && <section className="ent-panel" aria-label="Audit checkpoint progress">
      <h2>Audit checkpoint progress</h2>
      <dl>
        <dt>Committed events</dt><dd>{checkpoint.committed_size.toLocaleString()}</dd>
        <dt>Signed checkpoint through event</dt>
        <dd>{(checkpoint.signature_confirmed_size ?? checkpoint.published_size).toLocaleString()}</dd>
        <dt>Independent witness confirmed through event</dt>
        <dd>{(checkpoint.witness_read_confirmed_size ?? checkpoint.published_size).toLocaleString()}</dd>
        <dt>Archive read verified through event</dt>
        <dd>{(checkpoint.archive_read_confirmed_size ?? checkpoint.published_size).toLocaleString()}</dd>
      </dl>
      {checkpoint.indexed_size > checkpoint.committed_size ? <Feedback error="The indexed checkpoint exceeds the current audit head." /> :
        checkpoint.published_size < checkpoint.committed_size &&
          (checkpoint.oldest_unpublished_seconds === null ? <Feedback error="The next audit event is unavailable." /> :
            <p>Oldest event awaiting publication is {Math.floor(checkpoint.oldest_unpublished_seconds).toLocaleString()} seconds old.</p>)}
    </section>}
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
  const [siemCursor, setSiemCursor] = useState("0");

  function download(content: string, filename: string, type: string) {
    const url = URL.createObjectURL(new Blob([content], { type }));
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function exportEvidence(kind: "audit" | "compliance") {
    void exportRequest.run(async () => {
      const bundle = await client.get<{ integrity_valid?: boolean; package?: { audit_cursor: { integrity_valid: boolean } } }>(
        kind === "audit" ? "/v1/audit/export" : "/v1/compliance/evidence",
      );
      download(JSON.stringify(bundle, null, 2), `syndra-${kind}-evidence.json`, "application/json");
      if (!(bundle.integrity_valid ?? bundle.package?.audit_cursor.integrity_valid)) throw new Error("Evidence downloaded. The server reported an integrity check failure.");
    }, "Evidence package downloaded.");
  }

  function exportSiem() {
    void exportRequest.run(async () => {
      const after = Number(siemCursor);
      if (!siemCursor.trim() || !Number.isSafeInteger(after) || after < 0) {
        throw new Error("Enter a valid audit sequence.");
      }
      const page = await client.mutate<{ events: Record<string, unknown>[]; next_after: number }>(
        "/v1/security/siem-export", "POST", { after, limit: 250 },
      );
      const ndjson = page.events.map((event) => JSON.stringify(event) + "\n").join("");
      download(ndjson, `syndra-audit-through-${page.next_after}.ndjson`, "application/x-ndjson");
      setSiemCursor(String(page.next_after));
    }, "SIEM event page downloaded.");
  }

  return <div className="ent-view">
    <div className="ent-controls">
      <SearchRecords label="Filter audit events" value={search} onChange={setSearch} />
      {["owner", "security_admin", "auditor"].includes(role) && <>
        <button type="button" disabled={exportRequest.pending} onClick={() => exportEvidence("audit")}>Export audit evidence</button>
        <button type="button" disabled={exportRequest.pending} onClick={() => exportEvidence("compliance")}>Export compliance evidence</button>
        <label>SIEM cursor <input type="number" min={0} step={1} value={siemCursor}
          disabled={exportRequest.pending} onChange={(event) => setSiemCursor(event.target.value)} /></label>
        <button type="button" disabled={exportRequest.pending} onClick={exportSiem}>Download SIEM event page</button>
      </>}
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
    {["owner", "security_admin", "auditor"].includes(role) &&
      <AuditAdministration client={client} role={role} onChanged={records.refresh} />}
  </div>;
}
