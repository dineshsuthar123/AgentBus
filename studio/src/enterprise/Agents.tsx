import { useState, type FormEvent } from "react";
import { CirclePlus } from "lucide-react";
import { dateLabel, requestPath, type Agent, type Client, type Principal } from "./client";
import { Collection, Empty, Feedback, SearchRecords, Status } from "./shared";
import { field, searchIncludes, useMutation, useRecords } from "./hooks";

export function AgentsView({ client, principal }: { client: Client; principal: Principal }) {
  const records = useRecords<Agent>(client, "/v1/agents");
  const [selected, setSelected] = useState("");
  const [search, setSearch] = useState("");
  const [creating, setCreating] = useState(false);
  const mutation = useMutation();
  const credentials = useMutation();
  const [issued, setIssued] = useState<{ agent: string; token: string; expires_at: string } | null>(null);
  const canRegister = !principal.scope && ["owner", "admin", "developer"].includes(principal.role);
  const canAdminister = ["owner", "admin", "security_admin"].includes(principal.role);
  const agents = records.data?.filter((agent) => searchIncludes(search, [agent.name, agent.id, agent.project, agent.environment, agent.framework, agent.provider, agent.owner_id, ...agent.capabilities])) ?? [];
  const current = records.data?.find((agent) => agent.id === selected);
  const canEdit = !principal.scope && (canAdminister || (principal.role === "developer" && current?.owner_id === principal.id));

  async function register(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const ok = await mutation.run(async () => {
      const result = await client.mutate<Agent>("/v1/agents", "POST", {
        name: field(data, "name"), project: field(data, "project"), environment: field(data, "environment"),
        framework: field(data, "framework") || undefined, provider: field(data, "provider") || undefined,
        version: field(data, "version") || undefined, owner_id: field(data, "owner_id") || undefined,
        capabilities: field(data, "capabilities").split(",").map((value) => value.trim()).filter(Boolean),
      });
      setSelected(result.id);
      records.refresh();
    }, "Agent registered.");
    if (ok) setCreating(false);
  }

  async function update(event: FormEvent<HTMLFormElement>, current: Agent) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    await mutation.run(async () => {
      await client.mutate(requestPath("agents", current.id), "PATCH", {
        owner_id: field(data, "owner_id") || undefined, version: field(data, "version") || undefined,
        ...(canAdminister ? { enabled: field(data, "enabled") === "true" } : {}),
      });
      records.refresh();
    }, "Agent updated.");
  }

  function issue(agentId: string) {
    void credentials.run(async () => {
      const response = await client.mutate<{ token: string; expires_at: string }>(requestPath("agents", agentId, "/credentials"), "POST", { ttl_seconds: 3600 });
      setIssued({ ...response, agent: agentId });
    }, "Credential issued.");
  }
  return <div className="ent-view">
    <div className="ent-controls">
      <SearchRecords label="Find an agent" value={search} onChange={setSearch} />
      {canRegister && <button className="ent-primary" onClick={() => setCreating(!creating)} type="button"><CirclePlus size={18} />{creating ? "Close registration" : "Register agent"}</button>}
    </div>
    {creating && <form className="ent-panel ent-form" onSubmit={(event) => void register(event)}>
      <h2>Register an agent</h2>
      <div className="ent-fields">
        <label>Name<input name="name" required maxLength={128} /></label>
        <label>Project<input name="project" required defaultValue="default" maxLength={128} /></label>
        <label>Environment<input name="environment" required defaultValue="development" maxLength={128} /></label>
        <label>Framework<input name="framework" maxLength={128} /></label>
        <label>Provider<input name="provider" maxLength={128} /></label>
        <label>Version<input name="version" maxLength={128} /></label>
        <label>Owner ID<input name="owner_id" maxLength={128} /></label>
        <label>Capabilities, comma separated<input name="capabilities" maxLength={1024} /></label>
      </div>
      <button className="ent-primary" type="submit" disabled={mutation.pending}>Register agent</button>
    </form>}
    <Feedback {...mutation} />
    <div className="ent-inspector">
      <section className="ent-panel">
        <h2>Registered agents</h2>
        <Collection {...records} empty="No agents have registered for this organization.">
          {agents.length === 0 ? <Empty>No agents match your search.</Empty> :
            <div className="ent-table-scroll" tabIndex={0} aria-label="Agents table">
              <table><thead><tr><th scope="col">Agent</th><th scope="col">Scope</th><th scope="col">State</th></tr></thead>
                <tbody>{agents.map((agent) => <tr key={agent.id}>
                  <td><button type="button" className="ent-item-link" onClick={() => { setIssued(null); setSelected(agent.id); }} aria-pressed={agent.id === selected}>{agent.name}</button><small>{agent.framework || "—"}</small></td>
                  <td>{agent.project}<small>{agent.environment}</small></td>
                  <td><Status value={agent.enabled ? "enabled" : "disabled"} /></td>
                </tr>)}</tbody></table>
            </div>}
        </Collection>
      </section>
      <section className="ent-panel ent-detail">
        <h2>Agent profile</h2>
        {current ? <div key={current.id}>
          <h3>{current.name}</h3>
          <dl className="ent-definitions"><dt>Identity</dt><dd><code>{current.id}</code></dd><dt>Provider</dt><dd>{current.provider || "—"}</dd><dt>Updated</dt><dd>{dateLabel(current.updated_at)}</dd></dl>
          <h3>Capabilities</h3>
          {current.capabilities.length ? <ul className="ent-tags">{current.capabilities.map((capability) => <li key={capability}>{capability}</li>)}</ul> : <p>No capabilities recorded.</p>}
          {canEdit && <form className="ent-form" onSubmit={(event) => void update(event, current)} key={current.updated_at}>
            <label>Owner ID<input name="owner_id" defaultValue={current.owner_id ?? ""} maxLength={128} /></label>
            <label>Version<input name="version" defaultValue={current.version ?? ""} maxLength={128} /></label>
            {canAdminister && <label>Agent state<select name="enabled" defaultValue={String(current.enabled)}><option value="true">Enabled</option><option value="false">Disabled</option></select></label>}
            <button type="submit" disabled={mutation.pending}>Save agent profile</button>
          </form>}
          {canEdit && current.enabled && <details>
            <summary>Agent credential</summary>
            {issued?.agent === current.id ? <div className="ent-form">
              <p>Copy the one-time credential to your approved secret storage. It expires {dateLabel(issued.expires_at)}.</p>
              <label>Issued token<input type="text" readOnly value={issued.token} spellCheck={false} autoComplete="off" /></label>
              <button type="button" onClick={() => setIssued(null)}>Hide credential</button>
            </div> : <button type="button" disabled={credentials.pending} onClick={() => issue(current.id)}>Issue one-hour credential</button>}
            <Feedback {...credentials} />
          </details>}
        </div> : <Empty>Select an agent to inspect its profile.</Empty>}
      </section>
    </div>
  </div>;
}
