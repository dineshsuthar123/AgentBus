import { useRef, useState, type FormEvent } from "react";
import { requestPath, type Client, type ResourceScope } from "./client";
import { useMutation, useRecords } from "./hooks";
import { Collection, Feedback } from "./shared";

interface MemberScope extends ResourceScope {
  principal_id: string;
  scopes?: ResourceScope[];
}

interface DraftScope {
  key: number;
  project: string;
  environment: string;
}

function grants(member: MemberScope): ResourceScope[] {
  return member.scopes?.length ? member.scopes : [{ project: member.project, environment: member.environment }];
}

export function ResourceScopeAdministration({ client }: { client: Client }) {
  const records = useRecords<MemberScope>(client, "/v1/members/resource-scopes");
  const mutation = useMutation();
  const nextKey = useRef(1);
  const [memberId, setMemberId] = useState("");
  const [editing, setEditing] = useState(false);
  const [scopeRows, setScopeRows] = useState<DraftScope[]>([{ key: 0, project: "", environment: "" }]);
  const [restoring, setRestoring] = useState<string | null>(null);

  function reset() {
    setMemberId("");
    setScopeRows([{ key: nextKey.current++, project: "", environment: "" }]);
    setEditing(false);
  }

  function edit(member: MemberScope) {
    setMemberId(member.principal_id);
    setScopeRows(grants(member).map(({ project, environment }) => ({
      key: nextKey.current++, project, environment: environment ?? "",
    })));
    setEditing(true);
  }

  function updateScope(key: number, name: "project" | "environment", value: string) {
    setScopeRows((rows) => rows.map((row) => row.key === key ? { ...row, [name]: value } : row));
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const scopes = scopeRows.map(({ project, environment }) => ({
      project: project.trim(), environment: environment.trim() || null,
    }));
    void mutation.run(async () => {
      await client.mutate(requestPath("members", memberId.trim(), "/resource-scopes"), "PUT", { scopes });
      records.refresh();
      reset();
    }, "Project access saved.");
  }

  function restore() {
    if (!restoring) return;
    void mutation.run(async () => {
      await client.mutate(requestPath("members", restoring, "/resource-scopes"), "DELETE", undefined);
      records.refresh();
      setRestoring(null);
      if (memberId === restoring) reset();
    }, "Organization-wide role access restored.");
  }

  return <section className="ent-panel ent-view">
    <h2>Project access</h2>
    <Feedback {...mutation} />
    <Collection {...records} empty="No member roles are restricted to project resources.">
      <ol className="ent-cards">{records.data?.map((member) => <li key={member.principal_id}>
        <strong>{member.principal_id}</strong>
        <div className="ent-actions">
          <button type="button" disabled={mutation.pending || Boolean(restoring)} onClick={() => edit(member)}>
            Edit project access
          </button>
          <button type="button" disabled={mutation.pending || Boolean(restoring)} onClick={() => setRestoring(member.principal_id)}>
            Restore organization-wide access
          </button>
        </div>
        {grants(member).map(({ project, environment }) => (
          <small key={JSON.stringify([project, environment])}>{project} · {environment ?? "All environments"}</small>
        ))}
      </li>)}</ol>
    </Collection>
    {restoring && <section className="ent-form" aria-label="Confirm organization-wide access">
      <p>Restore access to all projects and environments for <strong>{restoring}</strong> under their current role?</p>
      <div className="ent-actions">
        <button className="ent-danger" type="button" onClick={restore} disabled={mutation.pending}>Confirm restoration</button>
        <button type="button" onClick={() => setRestoring(null)} disabled={mutation.pending}>Cancel</button>
      </div>
    </section>}
    <form className="ent-form" onSubmit={save}>
      <label>Member ID<input name="principal_id" value={memberId} readOnly={editing}
        onChange={(event) => setMemberId(event.target.value)} maxLength={128} required /></label>
      <p className="ent-meta">Leave the environment blank to include all environments in the project.</p>
      {scopeRows.map((row) => <div className="ent-fields" key={row.key}>
        <label>Project<input value={row.project} onChange={(event) => updateScope(row.key, "project", event.target.value)}
          maxLength={128} required /></label>
        <label>Environment<input value={row.environment}
          onChange={(event) => updateScope(row.key, "environment", event.target.value)} maxLength={128} /></label>
        {scopeRows.length > 1 && <button type="button" onClick={() => setScopeRows((rows) => rows.filter((item) => item.key !== row.key))}
          disabled={mutation.pending || Boolean(restoring)} aria-label={"Remove grant " + (row.project || scopeRows.indexOf(row) + 1)}>
          Remove grant
        </button>}
      </div>)}
      <div className="ent-actions">
        <button type="button" onClick={() => {
          const key = nextKey.current++;
          setScopeRows((rows) => [...rows, { key, project: "", environment: "" }]);
        }} disabled={scopeRows.length >= 50 || mutation.pending || Boolean(restoring)}>Add grant</button>
        <button className="ent-primary" type="submit" disabled={mutation.pending || Boolean(restoring)}>Save project access</button>
        {editing && <button type="button" onClick={reset} disabled={mutation.pending || Boolean(restoring)}>Cancel edit</button>}
      </div>
    </form>
  </section>;
}
