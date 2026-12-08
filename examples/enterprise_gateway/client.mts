import { GatewayClient } from "../../sdk/typescript/gateway.ts";

const token = process.env.SYNDRA_GATEWAY_TOKEN;
if (!token) throw new Error("Set SYNDRA_GATEWAY_TOKEN to an agent credential");

const endpoint = process.env.SYNDRA_GATEWAY_URL ?? "http://127.0.0.1:8120/v1/mcp/label-fixture";
const sdk = new GatewayClient(endpoint, token);
const result = await sdk.callTool("read_label", {});
process.stdout.write(JSON.stringify(result, null, 2) + "\n");
