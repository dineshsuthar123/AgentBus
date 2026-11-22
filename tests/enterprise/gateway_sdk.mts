import assert from "node:assert/strict";
import { GatewayClient, GatewayError } from "../../sdk/typescript/gateway.ts";

const endpoint = process.env.SYNDRA_TEST_GATEWAY_ENDPOINT;
const token = process.env.SYNDRA_TEST_GATEWAY_TOKEN;
assert(endpoint && token);

const gateway = new GatewayClient(endpoint, token);
await assert.rejects(
  gateway.callTool("write", { value: "pending" }, {
    idempotencyKey: "typescript-pending",
    mirroredParameters: { Value: "pending" },
  }),
  (error) => error instanceof GatewayError &&
    error.status === 403 && error.code === 1001 && typeof error.actionId === "string",
);
const mirrored = "reviewed ✓";
const result = await gateway.callTool("echo", { value: mirrored }, {
  idempotencyKey: "typescript-read",
  mirroredParameters: { Value: mirrored },
});
assert.deepEqual(result.structuredContent, { value: mirrored });
await assert.rejects(
  gateway.discover(),
  (error) => error instanceof GatewayError && error.status === 429 && error.code === 1004,
);
