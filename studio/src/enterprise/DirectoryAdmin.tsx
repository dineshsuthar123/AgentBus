import { useState, type FormEvent } from "react";
import { dateLabel, requestPath, type Client } from "./client";
import { field, useMutation, useRecords } from "./hooks";
import { Collection, Feedback, Status } from "./shared";

interface DirectoryUser {
  id: string;
  user_name: string;
  enabled: boolean;
  updated_at: string;
}

interface DirectoryGroup {
  id: string;
  display_name: string;
  external_id: string | null;
  members: number;
  updated_at: string;
}

interface DirectoryCredential {
  id: string;
  label: string;
  principal_id: string;
  expires_at: string;
  revoked_at: string | null;
  expired: boolean;
}

export function DirectoryAdmin({ client }: { client: Client }) {
  const users = useRecords<DirectoryUser>(client, "/v1/directory/users");
  const groups = useRecords<DirectoryGroup>(client, "/v1/directory/groups");
  const credentials = useRecords<DirectoryCredential>(client, "/v1/directory/credentials");
  const issuance = useMutation();
  const revocation = useMutation();
  const [issued, setIssued] = useState<{ id: string; token: string } | null>(null);

  function issue(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const input = new FormData(form);
    setIssued(null);
    void issuance.run(async () => {
      const result = await client.mutate<{ id: string; token: string }>("/v1/directory/credentials", "POST", {
        label: field(input, "label"),
        ttl_hours: Number(field(input, "ttl")),
      });
      setIssued({ id: result.id, token: result.token });
      form.reset();
      credentials.refresh();
    }, "Provisioning credential created.");
  }

  function revoke(id: string) {
    void revocation.run(async () => {
      await client.mutate(requestPath("directory/credentials", id, "/revoke"), "POST", {});
      if (issued?.id === id) setIssued(null);
      credentials.refresh();
    }, "Provisioning credential revoked.");
  }

  return <section className="ent-panel ent-view" aria-labelledby="directory-heading">
    <h2 id="directory-heading">Identity provider directory</h2>
    <p>SCIM endpoint <code>{window.location.origin}/scim/v2</code></p>
    <div className="ent-two-up">
      <section>
        <h3>Provisioned users</h3>
        <Collection {...users} empty="No users have been provisioned through SCIM.">
          <ul className="ent-cards">{users.data?.map((user) => <li key={user.id}>
            <span>{user.user_name}</span><Status value={user.enabled ? "active" : "disabled"} />
            <small>Updated {dateLabel(user.updated_at)}</small>
          </li>)}</ul>
        </Collection>
      </section>
      <section>
        <h3>Provisioned groups</h3>
        <Collection {...groups} empty="No groups have been provisioned through SCIM.">
          <ul className="ent-cards">{groups.data?.map((group) => <li key={group.id}>
            <span>{group.display_name}</span><span>{group.members} {group.members === 1 ? "member" : "members"}</span>
            {group.external_id && <small>{group.external_id}</small>}
          </li>)}</ul>
        </Collection>
      </section>
    </div>
    <h3>Provisioning credentials</h3>
    <form className="ent-form" onSubmit={issue}>
      <div className="ent-fields">
        <label>Provider label<input name="label" minLength={1} maxLength={255} required /></label>
        <label>Expires after (hours)<input name="ttl" type="number" min={1} max={720} defaultValue={24} required /></label>
      </div>
      <button type="submit" disabled={issuance.pending}>Issue provisioning credential</button>
    </form>
    <Feedback {...issuance} />
    {issued && <div className="ent-form">
      <label>One-time provisioning token<input value={issued.token} readOnly autoComplete="off" spellCheck={false} onClick={(event) => event.currentTarget.select()} /></label>
      <button type="button" onClick={() => setIssued(null)}>Hide token</button>
    </div>}
    <Feedback {...revocation} />
    <Collection {...credentials} empty="No provisioning credentials are recorded.">
      <ul className="ent-cards">{credentials.data?.map((credential) => <li key={credential.id}>
          <span>{credential.label}</span>
          <Status value={credential.revoked_at ? "revoked" : credential.expired ? "expired" : "active"} />
          <small>Expires {dateLabel(credential.expires_at)}. Issued by {credential.principal_id}.</small>
          {!credential.revoked_at && !credential.expired && <button type="button" disabled={revocation.pending}
            onClick={() => revoke(credential.id)}>Revoke {credential.label}</button>}
        </li>)}</ul>
    </Collection>
  </section>;
}
