import { useState, type FormEvent } from "react";
import { asObject, dateLabel, requestPath, type Client, type Job, type Principal, type RuntimeCapabilities } from "./client";
import { Collection, Empty, Feedback, JsonBlock, Status } from "./shared";
import { field, useDetail, useMutation, useRecords } from "./hooks";
import { WorkflowAdministration } from "./WorkflowAdministration";

export function RuntimeView({ client, principal }: { client: Client; principal: Principal }) {
  const records = useRecords<Job>(client, "/v1/runtime/jobs");
  const canOperate = ["owner", "admin", "operator"].includes(principal.role);
  const canSubmit = canOperate || ["developer", "service_agent"].includes(principal.role);
  const capability = useDetail<RuntimeCapabilities>(client, "/v1/runtime/capabilities");
  const [selected, setSelected] = useState("");
  const [revision, setRevision] = useState(0);
  const detail = useDetail<Job>(client, selected ? requestPath("runtime/jobs", selected) : "", revision);
  const mutation = useMutation();
  const job = detail?.data;

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    void mutation.run(async () => {
      const result = await client.mutate<Job>("/v1/runtime/jobs", "POST", {
        kind: "digest.verify.v1", payload: {
          document: asObject(field(data, "document"), "Document"), expected_sha256: field(data, "expected_sha256"),
        },
        idempotency_key: field(data, "idempotency_key"), priority: Number(field(data, "priority")),
      });
      setSelected(result.id);
      records.refresh();
      setRevision((value) => value + 1);
    }, "Verification job submitted.");
  }

  function cancel(jobId: string) {
    void mutation.run(async () => {
      await client.mutate(requestPath("runtime/jobs", jobId, "/cancel"), "POST", {});
      records.refresh();
    }, "Cancellation requested.").finally(() => setRevision((value) => value + 1));
  }

  return <div className="ent-view">
    {capability?.error && <Feedback error={capability.error} />}
    {capability?.data && <div className="ent-banner">
      <strong>Hosted execution</strong><Status value={capability.data.hosted_execution_available ? "available" : "disabled"} />
      <span>Supported workflows {capability.data.supported_workflows.map(String).join(", ") || "—"}</span>
    </div>}
    {canSubmit && capability?.data?.supported_workflows.includes("digest.verify.v1") && <details className="ent-panel">
      <summary>Submit a digest verification job</summary>
      <form className="ent-form" onSubmit={submit}>
        <label>Document JSON<textarea className="ent-code-input" name="document" defaultValue="{}" rows={4} maxLength={65536} /></label>
        <div className="ent-fields">
          <label>Expected SHA-256<input name="expected_sha256" pattern="[a-f0-9]{64}" required /></label>
          <label>Idempotency key<input name="idempotency_key" required maxLength={128} /></label>
          <label>Priority<input type="number" min={-100} max={100} name="priority" defaultValue={0} /></label>
        </div>
        <button className="ent-primary" type="submit" disabled={mutation.pending}>Queue verification</button>
      </form>
    </details>}
    <Feedback {...mutation} />
    <div className="ent-inspector">
      <section className="ent-panel">
        <h2>Job queue</h2>
        <Collection {...records} empty="No durable jobs are recorded.">
          <div className="ent-table-scroll" tabIndex={0} aria-label="Durable jobs table">
            <table><thead><tr><th scope="col">Workflow</th><th scope="col">State</th><th scope="col">Attempt</th></tr></thead>
            <tbody>{records.data?.map((job) => <tr key={job.id}>
              <td><button className="ent-item-link" type="button" aria-pressed={selected === job.id} onClick={() => setSelected(job.id)}>{job.kind}</button><small>{job.id}</small></td>
              <td><Status value={job.status} /></td><td>{job.attempt}</td>
            </tr>)}</tbody></table>
          </div>
        </Collection>
      </section>
      <section className="ent-panel ent-detail">
        <h2>Job evidence</h2>
        {!selected ? <Empty>Select a job to inspect its execution.</Empty> : detail?.error ? <Feedback error={detail.error} /> :
          job ? <div className="ent-view">
            <div className="ent-detail-head"><h3>{job.kind}</h3><Status value={job.status} /></div>
            <dl className="ent-definitions"><dt>Job ID</dt><dd><code>{job.id}</code></dd><dt>Attempt</dt><dd>{job.attempt}</dd><dt>Lease fence</dt><dd>{job.fence}</dd><dt>Priority</dt><dd>{job.priority}</dd><dt>Updated</dt><dd>{dateLabel(job.updated_at)}</dd><dt>Lease expires</dt><dd>{dateLabel(job.lease_expires_at)}</dd></dl>
            {job.error_code && <p className="ent-error">{job.error_code}</p>}
            {job.result !== null && job.result !== undefined && <JsonBlock label="Workflow result" value={job.result} />}
            {job.attempts && <JsonBlock label="Attempt history" value={job.attempts} />}
            {!job.workflow_run_id && (canOperate || (canSubmit && job.requester_id === principal.id)) && /^(queued|running)$/i.test(job.status) && !job.cancel_requested && <button type="button" className="ent-danger" disabled={mutation.pending} onClick={() => cancel(job.id)}>Request cancellation</button>}
          </div> : <p className="ent-loading" role="status">Loading job…</p>}
      </section>
    </div>
    {principal.role !== "viewer" && <WorkflowAdministration client={client} principal={principal} />}
  </div>;
}
