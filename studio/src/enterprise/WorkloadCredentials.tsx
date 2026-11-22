import { useEffect, useRef, useState } from "react";
import { dateLabel, requestPath, type Client } from "./client";
import { useMutation, useRecords } from "./hooks";
import { Collection, Feedback, Status } from "./shared";

interface Credential {
  id: string;
  status: "ACTIVE" | "EXPIRED" | "REVOKED";
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
}

interface IssuedCredential {
  token: string;
  expires_at: string;
}

type Confirmation = { id: string; action: "rotate" | "revoke" };

export function WorkloadCredentials({ client, agentId, enabled, organizationWide }: {
  client: Client;
  agentId: string;
  enabled: boolean;
  organizationWide: boolean;
}) {
  const endpoint = requestPath("agents", agentId, "/credentials");
  const records = useRecords<Credential>(client, endpoint);
  const mutation = useMutation();
  const [issued, setIssued] = useState<IssuedCredential | null>(null);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const cancelButton = useRef<HTMLButtonElement>(null);
  const tokenInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (issued) tokenInput.current?.focus();
    else if (confirmation) cancelButton.current?.focus();
  }, [issued, confirmation]);
  const target = records.data?.find((credential) => credential.id === confirmation?.id);
  const canConfirm = confirmation?.action === "rotate"
    ? enabled && target?.status === "ACTIVE"
    : organizationWide && target !== undefined && target.status !== "REVOKED";
  const controlsLocked = mutation.pending || Boolean(issued) || Boolean(confirmation);

  function issue() {
    void mutation.run(async () => {
      const result = await client.mutate<IssuedCredential>(endpoint, "POST", { ttl_seconds: 3600 });
      setIssued(result);
    }, "Credential issued.").then(() => records.refresh());
  }

  function confirm() {
    if (!confirmation || !canConfirm) return;
    const credential = requestPath("agents/" + agentId + "/credentials", confirmation.id);
    const rotates = confirmation.action === "rotate";
    void mutation.run(async () => {
      if (rotates) {
        const result = await client.mutate<IssuedCredential>(credential + "/rotate", "POST", { ttl_seconds: 3600 });
        setIssued(result);
      } else {
        await client.mutate(credential, "DELETE", undefined);
      }
    }, rotates ? "Credential rotated." : "Credential revoked.").then(() => {
      setConfirmation(null);
      records.refresh();
    });
  }

  return <section className="ent-view">
    <h3>Workload credentials</h3>
    <Feedback {...mutation} />
    {organizationWide && enabled && <button type="button" disabled={controlsLocked} onClick={issue}>
      Issue one-hour credential
    </button>}
    {issued && <div className="ent-form">
      <p>Copy this one-time token to approved secret storage. It expires {dateLabel(issued.expires_at)}.</p>
      <label>One-time workload token<input
        ref={tokenInput} type="text" readOnly value={issued.token} spellCheck={false} autoComplete="off"
        onFocus={(event) => event.currentTarget.select()}
      /></label>
      <button type="button" onClick={() => setIssued(null)}>Hide token</button>
    </div>}
    {confirmation && <section className="ent-form" aria-label={"Confirm credential " + (confirmation.action === "rotate" ? "rotation" : "revocation")}>
      <p>
        {confirmation.action === "rotate"
          ? "Rotating issues a new one-hour credential and immediately revokes the current credential."
          : "Revoking immediately cuts off access for integrations using this credential."}
      </p>
      <p>Credential <code>{confirmation.id}</code></p>
      <div className="ent-actions">
        <button type="button" className="ent-danger" disabled={mutation.pending || !canConfirm} onClick={confirm}>
          {confirmation.action === "rotate" ? "Confirm rotation" : "Confirm revocation"}
        </button>
        <button ref={cancelButton} type="button" disabled={mutation.pending} onClick={() => setConfirmation(null)}>Cancel</button>
      </div>
    </section>}
    <Collection {...records} empty="No workload credentials have been recorded.">
      <ol className="ent-cards">{records.data?.map((credential) => <li key={credential.id}>
        <code>{credential.id}</code>
        <Status value={credential.status} />
        <small>Issued {dateLabel(credential.created_at)}. Expires {dateLabel(credential.expires_at)}.</small>
        {credential.revoked_at && <small>Revoked {dateLabel(credential.revoked_at)}.</small>}
        <div className="ent-actions">
          {enabled && credential.status === "ACTIVE" && <button
            type="button" disabled={controlsLocked} aria-label={"Rotate credential " + credential.id}
            onClick={() => setConfirmation({ id: credential.id, action: "rotate" })}
          >Rotate</button>}
          {organizationWide && credential.status !== "REVOKED" && <button
            type="button" disabled={controlsLocked} aria-label={"Revoke credential " + credential.id}
            onClick={() => setConfirmation({ id: credential.id, action: "revoke" })}
          >Revoke</button>}
        </div>
      </li>)}</ol>
    </Collection>
  </section>;
}
