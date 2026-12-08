import { useState, type FormEvent } from "react";
import { asObject, dateLabel, requestPath, type Client, type Principal } from "./client";
import { field, useDetail, useMutation, useRecords } from "./hooks";
import { Collection, Empty, Feedback, JsonBlock, Status } from "./shared";

type DefinitionSummary = { id: string; revision: number; name: string };
type Step = {
  id: string;
  workflow_step: string;
  worker_pool: string;
  status: string;
  attempt: number;
  fence: number;
  approval_role: string | null;
  approval_fingerprint: string | null;
  action_binding?: { action_id: string; fingerprint: string } | null;
  result: unknown;
  error_code: string | null;
};
type Definition = { definition: { steps: { id: string; depends_on: string[]; payload: unknown }[] } };
type Run = {
  id: string;
  definition_id: string;
  revision: number;
  requester_id: string;
  status: string;
  paused: boolean;
  cancel_requested: boolean;
  deadline_at: string;
  stop_reason: string | null;
  steps: Step[];
};
type Worker = { id: string; pool: string; last_seen_at: string };
const runtimePath = "/v1/runtime";

function Workers({ client }: { client: Client }) {
  const workers = useRecords<Worker>(client, runtimePath + "/workers");
  return <section className="ent-panel">
    <h2>Active workers</h2>
    <Collection {...workers} empty="No workers have checked in recently.">
      <div className="ent-table-scroll" tabIndex={0} aria-label="Active workers table">
        <table>
          <thead><tr><th scope="col">Pool</th><th scope="col">Worker</th><th scope="col">Last seen</th></tr></thead>
          <tbody>{workers.data?.map((worker) => <tr key={worker.id}>
            <td>{worker.pool}</td><td><code>{worker.id}</code></td><td>{dateLabel(worker.last_seen_at)}</td>
          </tr>)}</tbody>
        </table>
      </div>
    </Collection>
  </section>;
}

export function WorkflowAdministration({ client, principal }: { client: Client; principal: Principal }) {
  const definitions = useRecords<DefinitionSummary>(client, runtimePath + "/workflow-definitions");
  const runs = useRecords<Run>(client, runtimePath + "/workflow-runs");
  const [selected, setSelected] = useState("");
  const [revision, setRevision] = useState(0);
  const [activeStep, setActiveStep] = useState("");
  const detail = useDetail<Run>(client, selected ? requestPath("runtime/workflow-runs", selected) : "", revision);
  const run = detail?.data;
  const definitionPath = run ? requestPath("runtime/workflow-definitions", run.definition_id, "/" + run.revision) : "";
  const version = useDetail<Definition>(client, definitionPath);
  const step = run?.steps.find((entry) => entry.id === activeStep);
  const stepDefinition = version?.data?.definition.steps.find((entry) => entry.id === step?.workflow_step);
  const mutation = useMutation();
  const canManage = ["owner", "admin", "operator"].includes(principal.role);
  const canStart = canManage || ["developer", "service_agent"].includes(principal.role);
  const canCancel = canManage || (canStart && run?.requester_id === principal.id);
  const pendingRun = run?.status === "running" && !run.cancel_requested;
  const canReview = pendingRun && step?.status === "queued" && step.approval_fingerprint
    && run?.requester_id !== principal.id && step.approval_role === principal.role;

  function refresh() {
    runs.refresh();
    setRevision((value) => value + 1);
  }

  function selectRun(id: string) {
    setSelected(id);
    setActiveStep("");
  }

  function publish(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    void mutation.run(async () => {
      const definition = asObject(field(data, "definition"), "Workflow definition");
      await client.mutate(requestPath("runtime/workflow-definitions", field(data, "definition_id")), "PUT", {
        ...definition, expected_revision: Number(field(data, "expected_revision")),
      });
      definitions.refresh();
    }, "Workflow revision published.");
  }

  function launch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const [definitionId, definitionRevision] = field(data, "workflow_revision").split("/");
    void mutation.run(async () => {
      const bindings = field(data, "action_bindings");
      const started = await client.mutate<Run>(runtimePath + "/workflow-runs", "POST", {
        definition_id: definitionId,
        revision: Number(definitionRevision),
        idempotency_key: field(data, "idempotency_key"),
        attempt_budget: Number(field(data, "attempt_budget")),
        deadline_seconds: Number(field(data, "deadline_seconds")),
        ...(bindings ? { action_bindings: asObject(bindings, "Counter action bindings") } : {}),
      });
      selectRun(started.id);
      refresh();
    }, "Workflow queued.");
  }

  function control(command: "pause" | "resume" | "cancel") {
    if (!run) return;
    void mutation.run(async () => {
      await client.mutate(requestPath("runtime/workflow-runs", run.id, "/control/" + command), "POST", {});
      refresh();
    }, "Workflow control updated.");
  }

  function review(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!run || !step?.approval_fingerprint) return;
    const button = (event.nativeEvent as SubmitEvent).submitter;
    const decision = button instanceof HTMLButtonElement ? button.value : "";
    if (decision !== "approve" && decision !== "reject") return;
    const fingerprint = step.approval_fingerprint;
    void mutation.run(async () => {
      const path = requestPath("runtime/workflow-runs", run.id, "/steps/" + step.workflow_step + "/approval");
      await client.mutate(path, "POST", { fingerprint, decision });
      refresh();
    }, "Decision recorded.");
  }

  return <>
    <section className="ent-panel">
      <h2>Workflow definitions</h2>
      <Collection {...definitions} empty="No workflow definitions are published.">
        <ul>{definitions.data?.map((definition) => <li key={definition.id}>
          {definition.name} <small>{definition.id}, revision {definition.revision}</small>
        </li>)}</ul>
      </Collection>
      {canManage && <details>
        <summary>Publish a workflow revision</summary>
        <form className="ent-form" onSubmit={publish}>
          <div className="ent-fields">
            <label>Definition ID<input name="definition_id" pattern="[A-Za-z0-9][A-Za-z0-9._\-]{0,127}" required /></label>
            <label>Current revision<input name="expected_revision" type="number" min={0} defaultValue={0} required /></label>
          </div>
          <label>Workflow definition JSON<textarea name="definition" className="ent-code-input" rows={6}
            defaultValue={'{\n  "name": "",\n  "steps": []\n}'} required maxLength={245760} /></label>
          <button className="ent-primary" type="submit" disabled={mutation.pending}>Publish revision</button>
        </form>
      </details>}
      {canStart && !!definitions.data?.length && <details>
        <summary>Start a workflow run</summary>
        <form className="ent-form" onSubmit={launch}>
          <div className="ent-fields">
            <label>Workflow revision<select name="workflow_revision" required>
              {definitions.data.map((definition) => <option key={definition.id} value={definition.id + "/" + definition.revision}>
                {definition.name}, revision {definition.revision}
              </option>)}
            </select></label>
            <label>Run idempotency key<input name="idempotency_key" minLength={8} maxLength={150} required /></label>
            <label>Attempt budget<input name="attempt_budget" type="number" min={1} max={160} defaultValue={32} required /></label>
            <label>Deadline in seconds<input name="deadline_seconds" type="number" min={1} max={86400} defaultValue={3600} required /></label>
          </div>
          {principal.role === "service_agent" && <label>Counter action bindings JSON
            <textarea className="ent-code-input" name="action_bindings" rows={3} maxLength={8192}
              placeholder={'{"step-id":{"action_id":"","fingerprint":""}}'} />
          </label>}
          <button className="ent-primary" type="submit" disabled={mutation.pending}>Queue workflow</button>
        </form>
      </details>}
      <Feedback {...mutation} />
    </section>
    <div className="ent-inspector">
      <section className="ent-panel">
        <h2>Workflow runs</h2>
        <Collection {...runs} empty="No workflow runs are recorded.">
          <div className="ent-table-scroll" tabIndex={0} aria-label="Workflow runs table">
            <table>
              <thead><tr><th scope="col">Definition</th><th scope="col">Revision</th><th scope="col">State</th></tr></thead>
              <tbody>{runs.data?.map((entry) => <tr key={entry.id}>
                <td><button className="ent-item-link" type="button" aria-pressed={selected === entry.id}
                  onClick={() => selectRun(entry.id)}>{entry.definition_id}</button><small>{entry.id}</small></td>
                <td>{entry.revision}</td><td><Status value={entry.paused ? "paused" : entry.status} /></td>
              </tr>)}</tbody>
            </table>
          </div>
        </Collection>
      </section>
      <section className="ent-panel ent-detail">
        <h2>Workflow run evidence</h2>
        {!selected && <Empty>Select a workflow run to inspect its steps.</Empty>}
        {detail?.error && <Feedback error={detail.error} />}
        {selected && !detail && <p role="status">Loading workflow run…</p>}
        {run && <div className="ent-view">
          <dl className="ent-definitions"><dt>Deadline</dt><dd>{dateLabel(run.deadline_at)}</dd>
            {run.stop_reason && <><dt>Stop reason</dt><dd>{run.stop_reason === "deadline_exceeded" ? "Deadline exceeded" : "Requester access revoked"}</dd></>}
          </dl>
          <button type="button" onClick={refresh}>Refresh run</button>
          {pendingRun && canManage && <button type="button" disabled={mutation.pending}
            onClick={() => control(run.paused ? "resume" : "pause")}>{run.paused ? "Resume run" : "Pause run"}</button>}
          {pendingRun && canCancel && <button className="ent-danger" type="button" disabled={mutation.pending}
            onClick={() => control("cancel")}>Cancel run</button>}
          <div className="ent-table-scroll" tabIndex={0} aria-label="Workflow steps table">
            <table>
              <thead><tr><th scope="col">Step</th><th scope="col">Pool</th><th scope="col">State</th><th scope="col">Attempts</th></tr></thead>
              <tbody>{run.steps.map((entry) => <tr key={entry.id}>
                <td><button className="ent-item-link" type="button" aria-pressed={entry.id === activeStep}
                  onClick={() => setActiveStep(entry.id)}>{entry.workflow_step}</button></td>
                <td>{entry.worker_pool}</td>
                <td><Status value={entry.status} /></td><td>{entry.attempt}</td>
              </tr>)}</tbody>
            </table>
          </div>
          {step && <div className="ent-view">
            <h3>{step.workflow_step}</h3>
            <dl className="ent-definitions">
              <dt>Lease fence</dt><dd>{step.fence}</dd>
              {step.approval_role && <><dt>Approval role</dt><dd>{step.approval_role}</dd></>}
              {step.approval_fingerprint && <><dt>Approval fingerprint</dt><dd><code>{step.approval_fingerprint}</code></dd></>}
            </dl>
            {version?.error && <Feedback error={version.error} />}
            {stepDefinition && <JsonBlock label="Pinned step input" value={stepDefinition} />}
            {step.action_binding && <JsonBlock label="Bound action" value={step.action_binding} />}
            {!!stepDefinition?.depends_on.length && <JsonBlock label="Prerequisite results"
              value={Object.fromEntries(run.steps.filter((entry) => stepDefinition.depends_on.includes(entry.workflow_step))
                .map((entry) => [entry.workflow_step, entry.result]))} />}
            {step.error_code && <p className="ent-error">{step.error_code}</p>}
            {step.result !== null && <JsonBlock label="Step result" value={step.result} />}
            {canReview && stepDefinition && <form key={step.approval_fingerprint} className="ent-form" onSubmit={review}>
              <label><input type="checkbox" required />I reviewed the pinned input and prerequisite results.</label>
              <div className="ent-fields">
                <button type="submit" value="approve" disabled={mutation.pending}>Approve step</button>
                <button type="submit" value="reject" disabled={mutation.pending}>Reject and cancel run</button>
              </div>
            </form>}
          </div>}
        </div>}
      </section>
    </div>
    {(canManage || ["security_admin", "auditor"].includes(principal.role)) && <Workers client={client} />}
  </>;
}
