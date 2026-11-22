import { chromium } from "@playwright/test";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { URL } from "node:url";

const token = process.env.SYNDRA_ENTERPRISE_BROWSER_TOKEN;
const approvalResource = process.env.SYNDRA_ENTERPRISE_BROWSER_RESOURCE;
if (!token || !approvalResource) throw new Error("Provide an access token for the disposable preview.");
const origin = "http://127.0.0.1:17880";
const evidence = path.resolve(import.meta.dirname, "../../.tmp/enterprise-browser");
const axe = await readFile(new URL("../node_modules/axe-core/axe.min.js", import.meta.url), "utf8");
const browser = await chromium.launch({
  ...(process.env.SYNDRA_BROWSER_CHANNEL ? { channel: process.env.SYNDRA_BROWSER_CHANNEL } : {}),
  headless: true,
});
const states = [];
try {
  await mkdir(evidence, { recursive: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, reducedMotion: "reduce" });
  const page = await context.newPage();
  const errors = [];
  const external = [];
  page.on("pageerror", (error) => errors.push(error.name));
  context.on("request", (request) => {
    const url = new URL(request.url());
    if (["http:", "https:", "ws:", "wss:"].includes(url.protocol) && url.origin !== origin) external.push(url.origin);
  });
  async function check(state) {
    await page.evaluate(async () => {
      await globalThis.document.fonts.ready;
      await new Promise((resolve) => globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(resolve)));
    });
    await page.evaluate(axe);
    const findings = await page.evaluate(async () => globalThis.axe.run(globalThis.document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21aa"] },
    }));
    const overflow = await page.evaluate(() => globalThis.document.documentElement.scrollWidth > globalThis.innerWidth + 1);
    states.push({ state, overflow, violations: findings.violations.map(({ id, nodes }) => ({ id, targets: nodes.map((node) => ({ selector: node.target, details: node.any.map((item) => item.data) })) })) });
    await page.screenshot({ path: path.join(evidence, state + ".png"), fullPage: true });
  }

  const response = await page.goto(origin + "/enterprise/");
  if (!response?.ok() || !response.headers()["content-security-policy"]) throw new Error("Enterprise Studio CSP is missing.");
  await page.getByRole("heading", { name: "Connect to your organization" }).waitFor();
  await check("sign-in");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect" }).click();
  await page.getByRole("heading", { name: "Command center" }).waitFor();
  await page.getByText("Action activity over the past 24 hours").waitFor();
  await check("command-center");
  await page.getByRole("link", { name: "Agent registry" }).click();
  await page.getByText("Compose acceptance", { exact: true }).first().waitFor();
  await check("registry");
  await page.getByRole("link", { name: "Gateway activity" }).click();
  await page.getByText("preview-peer", { exact: false }).first().waitFor();
  await check("gateway");
  await page.getByRole("link", { name: "Approvals" }).click();
  const approvalRow = page.getByRole("row").filter({ hasText: approvalResource });
  await approvalRow.getByRole("button", { name: "postgres.counter.set" }).click();
  await page.getByLabel("Arguments").waitFor();
  await page.getByLabel("Decision reason").fill("Verified the disposable preview counter inputs");
  await page.getByLabel(/I reviewed the exact operation/).check();
  await check("approval");
  await page.getByRole("button", { name: "Approve", exact: true }).click();
  await page.getByText("Approval recorded.").waitFor();
  await page.getByRole("link", { name: "Investigations" }).click();
  await page.getByRole("button", { name: "repeated_denials" }).first().click();
  await page.getByLabel("New incident title").fill("Preview approval qualification");
  await page.getByRole("button", { name: "Open incident" }).click();
  await page.getByRole("heading", { name: "Incident timeline" }).waitFor();
  await check("incident");
  await page.getByRole("link", { name: "Audit ledger" }).click();
  await page.getByRole("heading", { name: "Audit retention and evidence anchors" }).waitFor();
  const downloaded = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download SIEM event page" }).click();
  const download = await downloaded;
  const content = await readFile(await download.path(), "utf8");
  const events = content.trim().split("\n").map((line) => JSON.parse(line));
  if (!download.suggestedFilename().endsWith(".ndjson") || !events.length ||
      events.some((event) => event.organization.id !== "preview-alpha" || Object.hasOwn(event, "details"))) {
    throw new Error("SIEM download did not contain the scoped audit projection.");
  }
  await check("audit-and-siem");
  await page.getByRole("link", { name: "Organization" }).click();
  for (const title of ["Project access", "Action lockdown", "Monthly dispatch budgets", "Subscription and metering", "Provisioning credentials"]) {
    await page.getByRole("heading", { name: title, exact: true }).waitFor();
  }
  await check("organization-administration");
  await page.keyboard.press("ControlOrMeta+k");
  await page.getByRole("searchbox", { name: "Find a workspace view" }).fill("verification");
  await page.getByRole("button", { name: "Verification" }).click();
  await page.getByRole("heading", { name: "Verification", exact: true }).waitFor();
  await page.getByRole("button", { name: "postgres.counter.set" }).first().click();
  await page.getByText("Operation fingerprint").waitFor();
  await check("verification");
  const alternateTheme = page.getByRole("button", { name: /Use (dark|light) theme/ });
  await alternateTheme.click();
  await page.setViewportSize({ width: 390, height: 844 });
  await check("verification-mobile");
  const storage = await page.evaluate(() => [globalThis.localStorage.length, globalThis.sessionStorage.length]);
  if (storage.some(Boolean)) throw new Error("Enterprise session unexpectedly used browser storage.");
  await page.reload();
  await page.getByRole("heading", { name: "Connect to your organization" }).waitFor();
  await writeFile(path.join(evidence, "result.json"), JSON.stringify({ states, errors, external }, null, 2));
  if (errors.length || external.length || states.some((item) => item.overflow || item.violations.length)) {
    throw new Error("Enterprise browser qualification failed.");
  }
} finally {
  await browser.close();
}
