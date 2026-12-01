import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import process from "node:process";

const require = createRequire(import.meta.url);
const cedar = require(resolve(process.argv[2]));
const scenarios = JSON.parse(readFileSync(0, "utf8"));
let checked = 0;
for (const [index, scenario] of scenarios.entries()) {
  const id = String(index);
  const policy = cedar.preparsePolicySet(id, { staticPolicies: scenario.policy });
  if (policy.type !== "success") throw new Error(`Generated policy set ${index} failed to parse`);
  for (const [sequence, { expected, ...request }] of scenario.requests.entries()) {
    const result = cedar.statefulIsAuthorized({ ...request, preparsedPolicySetId: id });
    if (result.type !== "success" || result.response.diagnostics.errors.length || result.response.decision !== expected) {
      throw new Error(`Native and Cedar disagree in ${index}.${sequence}: ${JSON.stringify(result)}`);
    }
    checked++;
  }
}
process.stdout.write(JSON.stringify({ cedar_version: cedar.getCedarVersion(), policy_sets: scenarios.length, checked }));
