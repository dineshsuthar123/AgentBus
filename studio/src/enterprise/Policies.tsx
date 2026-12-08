import { useState, type FormEvent } from "react";
import { FlaskConical } from "lucide-react";
import { asObject, dateLabel, policyEffects, type Client, type Policy, type Rule } from "./client";
import { Collection, Empty, Feedback, JsonBlock } from "./shared";
import { field, useMutation, useRecords } from "./hooks";

export function PoliciesView({ client, role }: { client: Client; role: string }) {
  const records = useRecords<Policy>(client, "/v1/policies");
  const canPublish = ["owner", "admin", "policy_admin"].includes(role);
  const [selected, setSelected] = useState<number | null>(null);
  const [compare, setCompare] = useState<number | null>(null);
  const [source, setSource] = useState("[]");
  const [reviewedSource, setReviewedSource] = useState<string | null>(null);
  function updateSource(value: string) {
    setReviewedSource(null);
    setSource(value);
  }
  const [result, setResult] = useState<unknown>();
  const publish = useMutation();
  const simulation = useMutation();
  const versions = records.data ?? [];
  const current = versions.find(({ version }) => version === selected) ?? versions[0];
  const comparison = versions.find(({ version }) => version === compare);
  const before = new Map(comparison?.rules.map((rule) => [rule.name, JSON.stringify(rule)]));
  const after = new Map(current?.rules.map((rule) => [rule.name, JSON.stringify(rule)]));
  const changes = [...new Set([...before.keys(), ...after.keys()])].filter((name) => before.get(name) !== after.get(name));

  function addRule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void publish.run(async () => {
      const rules: unknown = JSON.parse(source);
      if (!Array.isArray(rules)) throw new Error("Rule source must be a JSON array.");
      const rule: Rule = {
        name: field(data, "name"), effect: field(data, "effect") as Rule["effect"], operation: field(data, "operation"),
        resource: field(data, "exact_resource") || undefined,
        resource_prefix: field(data, "resource_prefix") || undefined,
        project: field(data, "project") || undefined, environment: field(data, "environment") || undefined,
        agent_id: field(data, "agent_id") || undefined,
      };
      if (rule.effect === "REQUIRE_APPROVAL") {
        const stages: unknown = JSON.parse(field(data, "stages") || "[]");
        if (!Array.isArray(stages) || stages.length === 0) throw new Error("Supply one or more approval stages in JSON.");
        rule.approval_stages = stages;
      }
      updateSource(JSON.stringify([...rules, rule], null, 2));
      form.reset();
    }, "Rule added to the draft.");
  }

  function publishVersion(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void publish.run(async () => {
      if (reviewedSource !== source) throw new Error("Review this policy source before publishing.");
      const rules: unknown = JSON.parse(source);
      if (!Array.isArray(rules)) throw new Error("Rule source must be a JSON array.");
      const result = await client.mutate<Policy>("/v1/policies", "POST", { rules });
      setReviewedSource(null);
      setSelected(result.version);
      records.refresh();
    }, "Published a new policy version.");
  }

  function simulate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    setResult(undefined);
    void simulation.run(async () => {
      const action = {
        agent_id: field(data, "agent_id"), operation: field(data, "operation"), resource: field(data, "resource"),
        arguments: asObject(field(data, "arguments"), "Arguments"), idempotency_key: crypto.randomUUID(),
      };
      if (data.has("compare_draft")) {
        const rules: unknown = JSON.parse(source);
        if (!Array.isArray(rules)) throw new Error("Draft rule source must be a JSON array.");
        setResult(await client.mutate("/v1/policies/simulate", "POST", { policy: { rules }, action }));
      } else {
        setResult(await client.mutate("/v1/actions/evaluate", "POST", action));
      }
    });
  }

  return <div className="ent-view">
    <section className="ent-panel">
      <h2>Published policy versions</h2>
      <Collection {...records} empty="No policy versions are published.">
        {current && <div className="ent-view">
          <div className="ent-fields">
            <label>Inspect version<select value={current.version} onChange={(event) => setSelected(Number(event.target.value))}>{versions.map((policy) => <option value={policy.version} key={policy.version}>Version {policy.version}</option>)}</select></label>
            <label>Compare with<select value={compare ?? ""} onChange={(event) => setCompare(event.target.value ? Number(event.target.value) : null)}><option value="">Choose a version</option>{versions.map((policy) => <option value={policy.version} key={policy.version}>Version {policy.version}</option>)}</select></label>
          </div>
          <p className="ent-meta">Published {dateLabel(current.published_at)} by {current.author_id}</p>
          {comparison && <div className="ent-compare">
            <h3>Rule changes from version {comparison.version}</h3>
            {changes.length ? <ul>{changes.map((name) => <li key={name}><strong>{name}</strong> {before.has(name) ? (after.has(name) ? "changed" : "removed") : "added"}</li>)}</ul> : <p>No rule changes.</p>}
          </div>}
          <details><summary>Inspect rule source</summary><JsonBlock label={"Version " + current.version + " rules"} value={current.rules} /></details>
          {canPublish && <button type="button" onClick={() => updateSource(JSON.stringify(current.rules, null, 2))}>Copy version into editor</button>}
        </div>}
      </Collection>
    </section>
    <div className="ent-two-up">
      {canPublish && <section className="ent-panel">
        <h2>Author a version</h2>
        <details><summary>Build a rule</summary><form className="ent-form" onSubmit={addRule}>
          <label>Rule name<input name="name" required maxLength={128} /></label>
          <label>Operation<input name="operation" required maxLength={200} /></label>
          <label>Effect<select name="effect">{policyEffects.map((effect) => <option key={effect}>{effect}</option>)}</select></label>
          <label>Exact resource<input name="exact_resource" maxLength={500} /></label>
          <label>Resource prefix<input name="resource_prefix" maxLength={512} /></label>
          <div className="ent-fields"><label>Project<input name="project" /></label><label>Environment<input name="environment" /></label></div>
          <label>Agent ID<input name="agent_id" /></label>
          <label>Approval stages for approval rules<textarea name="stages" rows={2} placeholder='[{"role":"approver","count":1}]' /></label>
          <button type="submit" disabled={publish.pending}>Add rule to draft</button>
        </form></details>
        <form className="ent-form" onSubmit={publishVersion}>
          <label>Draft rule source<textarea className="ent-code-input" value={source} onChange={(event) => updateSource(event.target.value)} rows={8} maxLength={65536} required spellCheck={false} /></label>
          <label className="ent-checkbox"><input type="checkbox" checked={reviewedSource === source} onChange={(event) => setReviewedSource(event.target.checked ? source : null)} required /> I reviewed this source and intend to publish it.</label>
          <button className="ent-primary" type="submit" disabled={publish.pending}>Publish version</button>
        </form>
        <Feedback {...publish} />
      </section>}
      <section className="ent-panel">
        <h2>Simulate a policy decision</h2>
        <form className="ent-form" onSubmit={simulate}>
          <label>Agent ID<input name="agent_id" required maxLength={128} /></label>
          <label>Operation<input name="operation" required maxLength={200} /></label>
          <label>Resource<input name="resource" required maxLength={512} /></label>
          <label>Arguments JSON<textarea className="ent-code-input" name="arguments" rows={4} defaultValue="{}" maxLength={65536} required spellCheck={false} /></label>
          {canPublish && <label className="ent-checkbox"><input name="compare_draft" type="checkbox" /> Compare the draft with the active policy</label>}
          <button type="submit" disabled={simulation.pending}><FlaskConical size={17} />{simulation.pending ? "Evaluating…" : "Evaluate"}</button>
        </form>
        <Feedback {...simulation} />
        {result === undefined ? <Empty>Run an evaluation to see the policy decision.</Empty> : <JsonBlock label="Decision details" value={result} />}
      </section>
    </div>
  </div>;
}
