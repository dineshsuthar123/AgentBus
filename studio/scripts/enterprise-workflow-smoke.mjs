import { chromium, expect } from "@playwright/test";
import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import process from "node:process";

const origin = "http://127.0.0.1:17880";
const { SYNDRA_WORKFLOW_OWNER: ownerToken, SYNDRA_WORKFLOW_REVIEWER: reviewerToken,
  SYNDRA_WORKFLOW_FIXTURE: fixture } = process.env;
if (!ownerToken || !reviewerToken || !/^qualify-[0-9a-f]{32}$/.test(fixture ?? "")) {
  throw new Error("Provide both disposable identities and the workflow fixture ID.");
}
const destination = path.resolve(import.meta.dirname, "../../.tmp/enterprise-workflow-browser");
const browser = await chromium.launch({
  ...(process.env.SYNDRA_BROWSER_CHANNEL ? { channel: process.env.SYNDRA_BROWSER_CHANNEL } : {}),
  headless: true,
});
const trace = [];
try {
  async function open(token) {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
    page.on("pageerror", (error) => trace.push(error.name));
    await page.goto(origin + "/enterprise/");
    await page.getByLabel("Access token").fill(token);
    await page.getByRole("button", { name: "Connect" }).click();
    await page.getByRole("link", { name: "Runtime" }).click();
    await page.getByRole("heading", { name: "Workflow definitions" }).waitFor();
    return page;
  }

  const owner = await open(ownerToken);
  const input = { fixture };
  const expected = createHash("sha256").update(JSON.stringify(input)).digest("hex");
  await owner.getByText("Publish a workflow revision", { exact: true }).click();
  await owner.getByLabel("Definition ID").fill(fixture);
  await owner.getByLabel("Workflow definition JSON").fill(JSON.stringify({
    name: "Browser workflow qualification",
    steps: [{
      id: "approved",
      kind: "digest.verify.v1",
      approval_role: "approver",
      max_attempts: 2,
      payload: { document: input, expected_sha256: expected },
    }],
  }));
  await owner.getByRole("button", { name: "Publish revision" }).click();
  await owner.getByText("Workflow revision published.").waitFor();
  await owner.getByText("Start a workflow run", { exact: true }).click();
  await owner.getByLabel("Workflow revision").selectOption(fixture + "/1");
  await owner.getByLabel("Run idempotency key").fill(fixture);
  await owner.getByRole("button", { name: "Queue workflow" }).click();
  await owner.getByText("Workflow queued.").waitFor();

  const reviewer = await open(reviewerToken);
  await reviewer.getByRole("button", { name: fixture, exact: true }).click();
  const step = reviewer.getByRole("button", { name: "approved", exact: true });
  await step.click();
  await expect(reviewer.getByLabel("Pinned step input")).toContainText(expected);
  const fingerprint = reviewer.getByText("Approval fingerprint", { exact: true }).locator("xpath=following-sibling::dd[1]");
  await expect(fingerprint).toHaveText(/^[0-9a-f]{64}$/);
  await reviewer.getByText("I reviewed the pinned input and prerequisite results.", { exact: true }).click();
  await reviewer.getByRole("button", { name: "Approve step" }).click();
  await reviewer.getByText("Decision recorded.").waitFor();

  await expect.poll(async () => {
    await reviewer.getByRole("button", { name: "Refresh run" }).click();
    return (await reviewer.getByLabel("Step result").count()) > 0;
  }, { timeout: 15_000 }).toBe(true);
  await expect(reviewer.getByLabel("Step result")).toContainText('"match": true');
  await expect(reviewer.getByLabel("Step result")).toContainText(expected);
  await reviewer.getByRole("heading", { name: "Workflow run evidence" }).waitFor();
  await mkdir(destination, { recursive: true });
  await reviewer.getByRole("heading", { name: "Workflow run evidence" }).locator("..")
    .screenshot({ path: path.join(destination, "review-and-verification.png") });
  await writeFile(path.join(destination, "result.json"), JSON.stringify({
    distinct_browser_identities: true, pinned_input_reviewed: true,
    server_bound_fingerprint: true, verified: true, page_errors: trace,
  }, null, 2) + "\n");
  if (trace.length) throw new Error("Workflow browser journey reported a page error.");
} finally {
  await browser.close();
}
