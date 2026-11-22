import { useState } from "react";
import { RefreshCw } from "lucide-react";
import { dateLabel, requestPath, titleCase, type Client } from "./client";
import { useDetail, useMutation, useRecords } from "./hooks";
import { Collection, Empty, Feedback, Status } from "./shared";

const collectorResource = "security/siem/collectors";
type DeliveryState = "pending" | "sending" | "delivered" | "dead";

interface Collector {
  id: string;
  enabled: boolean;
  configuration: "available" | "missing" | "changed";
}

interface Delivery {
  sequence: number;
  state: DeliveryState;
  attempts: number;
  due_at: string;
  last_attempt_at: string | null;
  last_status: number | null;
  last_error: string | null;
}

interface DeliveryPage {
  items: Delivery[];
  next_before_sequence: number | null;
}

const configurationLabel = {
  available: "Approved configuration",
  missing: "Configuration missing",
  changed: "Configuration changed",
};

export function SiemDelivery({ client, role }: { client: Client; role: string }) {
  const canManage = role === "owner" || role === "security_admin";
  if (!canManage && role !== "auditor") return null;
  return <SiemCollectors client={client} canManage={canManage} />;
}

function SiemCollectors({ client, canManage }: { client: Client; canManage: boolean }) {
  const collectors = useRecords<Collector>(client, "/v1/" + collectorResource);
  const [selectedId, setSelectedId] = useState("");
  const collector = collectors.data?.find(({ id }) => id === selectedId) ?? collectors.data?.[0];
  const mutation = useMutation();
  const [deliveryRevision, setDeliveryRevision] = useState(0);

  function toggle(item: Collector) {
    void mutation.run(async () => {
      await client.mutate(requestPath(collectorResource, item.id), "PUT", { enabled: !item.enabled });
      collectors.refresh();
      setDeliveryRevision((value) => value + 1);
    }, item.enabled ? "Collector disabled." : "Collector enabled.");
  }

  function retry(item: Collector, sequence: number) {
    void mutation.run(async () => {
      await client.mutate(requestPath(collectorResource, item.id, `/deliveries/${sequence}/retry`), "POST", {});
      setDeliveryRevision((value) => value + 1);
    }, "Delivery requeued.");
  }

  return <section className="ent-panel ent-view" aria-labelledby="siem-delivery-heading">
    <h2 id="siem-delivery-heading">SIEM delivery</h2>
    <Feedback {...mutation} />
    <Collection {...collectors} empty="No SIEM collectors are registered for this organization.">
      {collector && <>
        <label className="ent-filter">Collector
          <select value={collector.id} onChange={(event) => setSelectedId(event.currentTarget.value)}>
            {collectors.data?.map(({ id }) => <option key={id} value={id}>{id}</option>)}
          </select>
        </label>
        <div className="ent-actions">
          <Status value={collector.enabled ? "enabled" : "disabled"} />
          <Status value={configurationLabel[collector.configuration]} />
          {canManage && <button type="button"
            disabled={mutation.pending || (!collector.enabled && collector.configuration !== "available")}
            onClick={() => toggle(collector)}>
            {collector.enabled ? "Disable collector" : "Enable collector"}
          </button>}
        </div>
        <DeliveryHistory key={collector.id} client={client} collector={collector}
          canRetry={canManage && collector.enabled && collector.configuration === "available"}
          pending={mutation.pending} revision={(collectors.updated?.getTime() ?? 0) + deliveryRevision}
          onRetry={(sequence) => retry(collector, sequence)} />
      </>}
    </Collection>
  </section>;
}

function DeliveryHistory({ client, collector, canRetry, pending, revision, onRetry }: {
  client: Client;
  collector: Collector;
  canRetry: boolean;
  pending: boolean;
  revision: number;
  onRetry: (sequence: number) => void;
}) {
  const [state, setState] = useState<DeliveryState | "">("");
  const [cursors, setCursors] = useState<number[]>([]);
  const [refresh, setRefresh] = useState(0);
  const beforeSequence = cursors.at(-1);
  const query = new URLSearchParams();
  if (state) query.set("state", state);
  if (beforeSequence !== undefined) query.set("before_sequence", String(beforeSequence));
  const listPath = requestPath(collectorResource, collector.id, "/deliveries");
  const deliveries = useDetail<DeliveryPage>(client, query.size ? `${listPath}?${query}` : listPath, revision + refresh);
  const page = deliveries?.data;
  const nextCursor = page?.next_before_sequence;

  return <>
    <h3>Delivery history</h3>
    <div className="ent-actions">
      <label className="ent-filter">Delivery status
        <select value={state} onChange={(event) => {
          setState(event.currentTarget.value as DeliveryState | "");
          setCursors([]);
        }}>
          <option value="">All statuses</option>
          <option value="pending">Pending</option>
          <option value="sending">Sending</option>
          <option value="delivered">Delivered</option>
          <option value="dead">Dead letters</option>
        </select>
      </label>
      <button type="button" className="ent-icon" aria-label="Refresh deliveries" onClick={() => setRefresh((value) => value + 1)}>
        <RefreshCw size={16} aria-hidden="true" />
      </button>
    </div>
    {deliveries?.error ? <Feedback error={deliveries.error} /> : !page ?
      <p className="ent-loading" role="status">Loading deliveries…</p> : page.items.length ?
        <div className="ent-table-scroll" tabIndex={0} aria-label="SIEM delivery history">
          <table>
            <thead><tr>
              <th scope="col">Audit sequence</th><th scope="col">Status</th><th scope="col">Attempts</th>
              <th scope="col">Last attempt</th><th scope="col">Next attempt</th><th scope="col">Last result</th>
              {canRetry && <th scope="col">Action</th>}
            </tr></thead>
            <tbody>{page.items.map((item) => <tr key={item.sequence}>
              <td>{item.sequence}</td>
              <td><Status value={item.state === "dead" ? "dead letter" : item.state} /></td>
              <td>{item.attempts}</td>
              <td>{dateLabel(item.last_attempt_at)}</td>
              <td>{dateLabel(item.state === "pending" ? item.due_at : null)}</td>
              <td>{item.last_status !== null ? `HTTP ${item.last_status}` : item.last_error ? titleCase(item.last_error) : "—"}</td>
              {canRetry && <td>{item.state === "dead" && Number.isSafeInteger(item.sequence) &&
                <button type="button" disabled={pending} aria-label={`Retry delivery ${item.sequence}`}
                  onClick={() => onRetry(item.sequence)}>Retry</button>}</td>}
            </tr>)}</tbody>
          </table>
        </div> : <Empty>{state === "dead" ? "No dead-letter deliveries." : "No deliveries match this view."}</Empty>}
    <div className="ent-actions">
      {cursors.length > 0 && <button type="button" onClick={() => setCursors((value) => value.slice(0, -1))}>Previous page</button>}
      {nextCursor != null && Number.isSafeInteger(nextCursor) &&
        <button type="button" onClick={() => setCursors((value) => [...value, nextCursor])}>Next page</button>}
    </div>
  </>;
}
