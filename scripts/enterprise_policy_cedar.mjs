import { performance } from "node:perf_hooks";
import path from "node:path";
import process from "node:process";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const cedar = require(path.resolve(process.argv[2]));
const count = Number(process.argv[3]);
const policies = `
permit(principal, action == Action::"read", resource == Resource::"topic")
  when { context.enabled && context.environment == "development" };
forbid(principal, action, resource) unless { context.enabled };
`;
if (cedar.preparsePolicySet("enterprisepreview", { staticPolicies: policies }).type !== "success") {
  throw new Error("Cedar policy failed to parse");
}
const request = {
  principal: { type: "Agent", id: "agent-a" },
  action: { type: "Action", id: "read" },
  resource: { type: "Resource", id: "topic" },
  entities: [],
  context: { enabled: true, environment: "development" },
  preparsedPolicySetId: "enterprisepreview",
};
for (const [enabled, decision] of [[true, "allow"], [false, "deny"]]) {
  const result = cedar.statefulIsAuthorized({ ...request, context: { ...request.context, enabled } });
  if (result.type !== "success" || result.response.decision !== decision) throw new Error("Cedar parity check failed");
}
for (let i = 0; i < 1000; i++) cedar.statefulIsAuthorized(request);
const start = performance.now();
for (let i = 0; i < count; i++) cedar.statefulIsAuthorized(request);
process.stdout.write(JSON.stringify({
  version: cedar.getCedarVersion(),
  iterations: count,
  nanoseconds_per_operation: (performance.now() - start) * 1e6 / count,
}));
