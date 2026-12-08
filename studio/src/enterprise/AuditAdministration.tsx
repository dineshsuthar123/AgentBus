import { useState, type FormEvent } from "react";
import { asObject, dateLabel, requestPath, type Client } from "./client";
import { field, useDetail, useMutation, useRecords } from "./hooks";
import { Collection, Feedback, JsonBlock, Status } from "./shared";

interface Retention {
  retention_days: number | null;
  retired_through: number;
  head_sequence: number;
  candidate_sequence: number | null;
  witnesses: string[];
}

interface Hold {
  id: string;
  from_sequence: number;
  through_sequence: number | null;
  case_reference: string;
  released_at: string | null;
}

interface RegisteredAnchor {
  sequence: number;
  witness_id: string;
  registered_at: string;
}

function optionalInteger(value: string): number | null {
  if (value === "") return null;
  const result = Number(value);
  if (!Number.isSafeInteger(result) || result <= 0) throw new Error("Enter a positive whole number.");
  return result;
}

export function AuditAdministration({ client, role, onChanged }: { client: Client; role: string; onChanged: () => void }) {
  const [revision, setRevision] = useState(0);
  const [challenge, setChallenge] = useState<unknown>();
  const retention = useDetail<Retention>(client, "/v1/audit/retention", revision);
  const holds = useRecords<Hold>(client, "/v1/audit/holds");
  const anchors = useRecords<RegisteredAnchor>(client, "/v1/audit/anchors");
  const mutation = useMutation();
  const managesEvidence = role === "owner" || role === "security_admin";
  const managesRetention = role === "owner";
  const policy = retention?.data;
  const eligible = (anchors.data ?? []).filter((anchor) =>
    policy && policy.candidate_sequence && Number.isSafeInteger(anchor.sequence) &&
    anchor.sequence > policy.retired_through && anchor.sequence <= policy.candidate_sequence &&
    policy.witnesses.includes(anchor.witness_id),
  );

  function refresh() {
    setRevision((value) => value + 1);
    holds.refresh();
    anchors.refresh();
    onChanged();
  }

  function submitPolicy(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    void mutation.run(async () => {
      await client.mutate("/v1/audit/retention", "PUT", { retention_days: optionalInteger(field(data, "days")) });
      refresh();
    }, "Retention policy saved.");
  }

  function submitHold(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void mutation.run(async () => {
      await client.mutate("/v1/audit/holds", "POST", {
        from_sequence: optionalInteger(field(data, "first")),
        through_sequence: optionalInteger(field(data, "last")),
        case_reference: field(data, "case"),
      });
      form.reset();
      refresh();
    }, "Legal hold created.");
  }

  function releaseHold(id: string) {
    void mutation.run(async () => {
      await client.mutate(requestPath("audit/holds", id, "/release"), "POST", {});
      refresh();
    }, "Legal hold released.");
  }

  function requestCheckpoint() {
    void mutation.run(async () => {
      setChallenge(await client.get("/v1/audit/anchor-challenge"));
    });
  }

  function submitReceipt(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void mutation.run(async () => {
      await client.mutate("/v1/audit/anchors", "POST", asObject(field(data, "receipt"), "Witness receipt"));
      form.reset();
      refresh();
    }, "Verified witness receipt registered.");
  }

  function retire(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void mutation.run(async () => {
      const key = field(data, "anchor");
      const selected = eligible.find((anchor) => anchor.sequence + ":" + anchor.witness_id === key);
      if (!selected || !data.has("confirmed")) throw new Error("Choose a checkpoint and confirm retirement.");
      await client.mutate("/v1/audit/retention/sweep", "POST", {
        through_sequence: selected.sequence, witness_id: selected.witness_id,
      });
      form.reset();
      refresh();
    }, "Audit prefix retired. Its signed checkpoint remains available.");
  }

  return <section className="ent-panel ent-view">
    <h2>Audit retention and evidence anchors</h2>
    <Feedback error={retention?.error} />
    <Feedback {...mutation} />
    {policy && <dl className="ent-definitions">
      <dt>Retention policy</dt><dd>{policy.retention_days === null ? "Retirement disabled" : policy.retention_days + " days"}</dd>
      <dt>Retired through sequence</dt><dd>{policy.retired_through}</dd>
      <dt>Eligible prefix boundary</dt><dd>{policy.candidate_sequence ?? "No eligible events"}</dd>
      <dt>Trusted witnesses</dt><dd>{policy.witnesses.join(", ") || "No witness configured"}</dd>
    </dl>}
    {managesRetention && policy && <form className="ent-form" onSubmit={submitPolicy} key={policy.retention_days}>
      <label>Retention period (days)<input name="days" type="number" min={1} max={36500} defaultValue={policy.retention_days ?? ""} /></label>
      <p className="ent-meta">Leave blank to disable further retirement.</p>
      <button type="submit" disabled={mutation.pending}>Save retention policy</button>
    </form>}
    <div className="ent-two-up">
      <div className="ent-view">
        <h3>Legal holds</h3>
        <Collection {...holds} empty="No legal holds are recorded.">
          <ol className="ent-cards">{holds.data?.map((hold) => <li key={hold.id}>
            <strong>{hold.case_reference}</strong>
            <Status value={hold.released_at ? "Released" : "Active"} />
            <small>{hold.from_sequence} to {hold.through_sequence ?? "current and future events"}</small>
            {managesEvidence && !hold.released_at && <button type="button" disabled={mutation.pending}
              onClick={() => releaseHold(hold.id)}>Release hold</button>}
          </li>)}</ol>
        </Collection>
        {managesEvidence && <form className="ent-form" onSubmit={submitHold}>
          <label>Case reference<input name="case" required maxLength={160} /></label>
          <div className="ent-fields">
            <label>First sequence<input name="first" type="number" min={1} required /></label>
            <label>Last sequence (optional)<input name="last" type="number" min={1} /></label>
          </div>
          <button type="submit" disabled={mutation.pending}>Create legal hold</button>
        </form>}
      </div>
      <div className="ent-view">
        <h3>Registered witness receipts</h3>
        <Collection {...anchors} empty="No external witness receipts are registered.">
          <ol className="ent-cards">{anchors.data?.map((anchor) => <li key={anchor.sequence + ":" + anchor.witness_id}>
            <strong>{anchor.witness_id}</strong><small>Sequence {anchor.sequence}</small><small>{dateLabel(anchor.registered_at)}</small>
          </li>)}</ol>
        </Collection>
        <button type="button" disabled={mutation.pending} onClick={requestCheckpoint}>Get checkpoint request</button>
        {challenge !== undefined && <JsonBlock label="Checkpoint request for the external witness" value={challenge} />}
        {managesEvidence && <form className="ent-form" onSubmit={submitReceipt}>
          <label>Signed witness receipt<textarea name="receipt" rows={4} required maxLength={8192} /></label>
          <button type="submit" disabled={mutation.pending}>Register witness receipt</button>
        </form>}
      </div>
    </div>
    {managesRetention && eligible.length > 0 && <form className="ent-form" onSubmit={retire}>
      <label>Retirement checkpoint<select name="anchor" defaultValue="" required>
        <option value="" disabled>Choose a signed checkpoint</option>
        {eligible.map((anchor) => <option key={anchor.sequence + ":" + anchor.witness_id} value={anchor.sequence + ":" + anchor.witness_id}>
          Through sequence {anchor.sequence} ({anchor.witness_id})
        </option>)}
      </select></label>
      <label><input name="confirmed" type="checkbox" required /> Permanently retire the eligible events through this checkpoint</label>
      <button type="submit" className="ent-danger" disabled={mutation.pending}>Retire audit prefix</button>
    </form>}
  </section>;
}
