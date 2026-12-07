import { createRequire } from "node:module";
import path from "node:path";
import process from "node:process";
import { readFile, writeFile } from "node:fs/promises";

const studio = process.env.SYNDRA_MEDIATION_STUDIO_DEPENDENCIES
  ?? path.resolve(import.meta.dirname, "..");
const { chromium, expect } = createRequire(path.join(studio, "package.json"))("@playwright/test");
const { SYNDRA_MEDIATION_ORIGIN: origin, SYNDRA_MEDIATION_OUTPUT: output,
  SYNDRA_MEDIATION_REVIEWER: reviewerToken, SYNDRA_MEDIATION_SECURITY: securityToken } = process.env;
const phase = process.argv[2];
if (!/^http:\/\/127\.0\.0\.1:[0-9]+$/.test(origin ?? "") || !output
    || !reviewerToken || !securityToken || !["review", "lockdown", "export"].includes(phase)) {
  throw new Error("Provide the owned loopback fixture, output and both disposable reviewer identities.");
}
const proof = JSON.parse(await readFile(path.join(output, "expected-review.json"), "utf8"));
const browser = await chromium.launch({
  ...(process.env.SYNDRA_BROWSER_CHANNEL ? { channel: process.env.SYNDRA_BROWSER_CHANNEL } : {}),
  headless: true,
});
const errors = [];
try {
  async function open(token, identity) {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1080 }, acceptDownloads: true });
    page.on("pageerror", (error) => errors.push(error.name));
    await page.goto(origin + "/enterprise/");
    await page.getByLabel("Access token").fill(token);
    await page.getByRole("button", { name: "Connect" }).click();
    await expect(page.getByRole("navigation", {name: "Enterprise workspace"})).toBeVisible();
    await expect(page.locator(".ent-session").getByText(identity, { exact: true })).toBeVisible();
    return page;
  }

  async function select(page, view, entry) {
    await page.getByRole("link", { name: view, exact: true }).click();
    await page.getByRole("row").filter({ hasText: entry.resource }).getByRole("button", {
      name: "http.business.invoice.set_status", exact: true,
    }).click();
    await expect(page.getByText(entry.id, { exact: true })).toBeVisible();
    await expect(page.getByText(entry.fingerprint, { exact: true })).toBeVisible();
  }

  const security = await open(securityToken, "security-reviewer");
  if (phase === "review") {
    const reviewer = await open(reviewerToken, "invoice-reviewer");
    for (const [page, reason] of [[reviewer, "Reviewed invoice revision and outcome"], [security, "Confirmed exact invoice write"]]) {
      for (const entry of proof.actions) {
        await select(page, "Approvals", entry);
        const argumentsView = page.getByLabel("Arguments");
        await expect(argumentsView).toBeVisible();
        expect(JSON.parse(await argumentsView.innerText())).toEqual(proof.arguments);
        await page.getByLabel("Decision reason").fill(reason);
        await page.getByLabel("I reviewed the exact operation and its fingerprint.").check();
        await page.getByRole("button", { name: "Approve", exact: true }).click();
        await expect(page.getByText("Approval recorded.")).toBeVisible();
      }
    }
  } else if (phase === "lockdown") {
    await select(security, "Verification", proof.actions[0]);
    await expect(security.getByText("Verified success", { exact: false }).first()).toBeVisible();
    await security.getByRole("link", { name: "Organization", exact: true }).click();
    await security.getByLabel("Reason for change").fill("Contain the disposable invoice incident");
    await security.getByRole("button", { name: "Block new dispatches" }).click();
    await expect(security.getByText("New dispatches blocked.")).toBeVisible();
  } else {
    await security.getByRole("link", { name: "Audit ledger", exact: true }).click();
    const download = security.waitForEvent("download");
    await security.getByRole("button", { name: "Export audit evidence" }).click();
    await (await download).saveAs(path.join(output, "studio-audit-export.json"));
    await expect(security.getByText("Evidence package downloaded.")).toBeVisible();
  }
  if (errors.length) throw new Error("The Studio journey reported a page error.");
  await writeFile(path.join(output, phase + ".json"), JSON.stringify({ phase, page_errors: errors }, null, 2) + "\n");
} finally {
  await browser.close();
}