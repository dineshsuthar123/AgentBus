import { chromium, expect } from "@playwright/test";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { URL } from "node:url";

const origin = new URL(process.env.SYNDRA_ENTERPRISE_BILLING_BROWSER_ORIGIN ?? "http://127.0.0.1:4174");
const token = process.env.SYNDRA_ENTERPRISE_BILLING_BROWSER_TOKEN;
const month = process.env.SYNDRA_ENTERPRISE_BILLING_BROWSER_MONTH;
if (origin.protocol !== "http:" || !["127.0.0.1", "[::1]"].includes(origin.hostname)
    || origin.username || origin.password || origin.pathname !== "/" || origin.search || origin.hash) {
  throw new Error("Use a credential-free loopback HTTP origin for the preview.");
}
if (!token || !month || !/^\d{4}-(0[1-9]|1[0-2])$/.test(month)) {
  throw new Error("Provide a disposable owner token and a closed UTC billing month in YYYY-MM format.");
}

const evidence = path.resolve(import.meta.dirname, "../../.tmp/enterprise-billing-browser");
const browser = await chromium.launch({
  ...(process.env.SYNDRA_BROWSER_CHANNEL ? { channel: process.env.SYNDRA_BROWSER_CHANNEL } : {}),
});
try {
  const page = await browser.newPage({ viewport: { width: 1366, height: 900 }, reducedMotion: "reduce" });
  await page.goto(origin.origin + "/enterprise/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect" }).click();
  await page.getByRole("link", { name: "Organization" }).click();
  await expect(page.getByText("1 / 5", { exact: true })).toBeVisible();
  await page.getByLabel("Billing month (UTC)").fill(month);
  const report = page.locator("section").filter({ has: page.getByRole("heading", { name: "Monthly usage report" }) });
  await expect(report.getByText("Closed", { exact: true })).toBeVisible();
  await expect(report.getByText("7", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "Create test invoice for " + month }).click();
  const invoice = page.getByRole("row").filter({ has: page.getByRole("rowheader", { name: month, exact: true }) });
  await expect(invoice.getByText("Draft", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Finalize " + month }).click();
  await expect(invoice.getByText("Open", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Simulate payment " + month }).click();
  await expect(invoice.getByText("Test paid", { exact: true })).toBeVisible();
  await expect(invoice.getByText(/^test_[0-9a-f]{64}$/)).toBeVisible();

  await mkdir(evidence, { recursive: true });
  await invoice.screenshot({ path: path.join(evidence, "test-paid-invoice.png") });
  await writeFile(path.join(evidence, "result.json"), JSON.stringify({ month, dispatches: 7, status: "test_paid" }) + "\n");
  process.stdout.write("Enterprise Studio closed-month test invoice journey passed.\n");
} finally {
  await browser.close();
}
