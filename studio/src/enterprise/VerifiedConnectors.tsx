import type { Client } from "./client";
import { useRecords } from "./hooks";
import { Collection, JsonBlock } from "./shared";

interface Connector {
  id: string;
  version: string;
  operation: string;
  resource_template: string;
  input_schema: unknown;
}

export function VerifiedConnectors({ client }: { client: Client }) {
  const catalog = useRecords<Connector>(client, "/v1/effect-connectors");
  return <section className="ent-panel" aria-labelledby="verified-connector-heading">
    <h2 id="verified-connector-heading">Verified connectors</h2>
    <Collection {...catalog} empty="No verified connectors are configured for this organization.">
      <ul className="ent-list">
        {catalog.data?.map((connector) => <li key={connector.id}>
          <strong>{connector.id}</strong> <small>Version {connector.version}</small>
          <dl className="ent-definitions">
            <dt>Operation</dt><dd><code>{connector.operation}</code></dd>
            <dt>Resource</dt><dd><code>{connector.resource_template}</code></dd>
          </dl>
          <p>An exact approval and matching resource revision are required. Independent observation verifies the recorded outcome.</p>
          <details>
            <summary>Input schema</summary>
            <JsonBlock label="Connector input schema" value={connector.input_schema} />
          </details>
        </li>)}
      </ul>
    </Collection>
  </section>;
}
