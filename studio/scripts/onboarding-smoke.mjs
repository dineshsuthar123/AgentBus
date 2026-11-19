import assert from "node:assert/strict";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import process from "node:process";
import { chromium } from "@playwright/test";

const { SYNDRA_ONBOARDING_WHEEL_PYTHON: python, SYNDRA_ONBOARDING_EVIDENCE: evidence,
  SYNDRA_ONBOARDING_TEST_DIR: testDir, SYNDRA_ONBOARDING_SANDBOX_URL: receiver,
  SYNDRA_ONBOARDING_SANDBOX_TOKEN: capability, SYNDRA_ONBOARDING_WHEEL_PATH: wheelPath } = process.env;
assert.ok(python && evidence && testDir && receiver && capability, "Run this test through tests/test_onboarding.py");
await mkdir(evidence, { recursive: true });
let offline = false;
let registrations = 0;
let offlineAttempts = 0;
const wheel = wheelPath ? await readFile(wheelPath) : undefined;
const relay = createServer(async (request, response) => {
  if (request.method === "GET" && request.url === "/candidate.whl" && wheel) {
    response.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Disposition": "attachment; filename=syndra-review.whl" });
    response.end(wheel);
    return;
  }
  if (request.url === "/v1/register") {
    if (offline) offlineAttempts++;
    else registrations++;
  }
  if (offline) {
    request.socket.destroy();
    return;
  }
  try {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const result = await globalThis.fetch(`${receiver}${request.url}`, {
      method: "POST", body: globalThis.Buffer.concat(chunks),
      headers: { "Content-Type": "application/json", Authorization: request.headers.authorization },
    });
    response.writeHead(result.status, { "Content-Type": "application/json" });
    response.end(await result.text());
  } catch {
    response.writeHead(503);
    response.end();
  }
});
await new Promise((resolve) => relay.listen(0, "127.0.0.1", resolve));
const relayUrl = `http://127.0.0.1:${relay.address().port}`;
const successes = [];
const workspace = path.join(testDir, "repo");
await mkdir(workspace, { recursive: true });
execFileSync("git", ["init", "-q", workspace], { stdio: "ignore" });

let browser;
let daemon;
async function stopStudio() {
  if (!daemon) return;
  const child = daemon;
  daemon = undefined;
  if (child.exitCode !== null || child.signalCode !== null) return;
  const ended = once(child, "exit");
  child.kill();
  await ended;
}

async function launchStudio(profile, width, { open = true } = {}) {
  const state = path.join(testDir, profile);
  await mkdir(state, { recursive: true });
  const env = { ...process.env, LOCALAPPDATA: state, APPDATA: state, XDG_CONFIG_HOME: state, XDG_STATE_HOME: state,
    SYNDRA_INSTALL_REGISTRATION_URL: relayUrl, SYNDRA_INSTALL_REGISTRATION_TOKEN: capability };
  daemon = spawn(python, ["-m", "syndra", "studio", "--workspace", workspace, "--registry-path", path.join(state, "registry.json"), "--no-open"], {
    cwd: workspace, env, stdio: ["ignore", "pipe", "pipe"], windowsHide: true,
  });
  const letLaunch = await new Promise((resolve, reject) => {
    let lines = "";
    const timer = globalThis.setTimeout(() => reject(new Error("Studio did not produce a launch URL")), 20_000);
    daemon.stdout.on("data", (chunk) => {
      lines += chunk;
      const match = /Open within 30 seconds: (http:\/\/127\.0\.0\.1:\d+\/[^\r\n]*)/.exec(lines);
      if (match) {
        globalThis.clearTimeout(timer);
        resolve(match[1]);
      }
    });
    daemon.once("error", (error) => { globalThis.clearTimeout(timer); reject(error); });
    daemon.once("exit", () => { globalThis.clearTimeout(timer); reject(new Error("Studio exited before opening")); });
  });
  if (!open) return;
  const context = await browser.newContext({ viewport: { width, height: 875 }, reducedMotion: "reduce" });
  const page = await context.newPage();
  await page.goto(letLaunch);
  await page.waitForURL(/\/studio\/(#.*)?$/);
  await page.getByRole("main").waitFor();
  return { page, context };
}

async function screenshot(page, name) {
  const narrow = await page.evaluate(() => globalThis.document.documentElement.scrollWidth > globalThis.innerWidth + 1);
  assert.equal(narrow, false, `${name} overflows the viewport`);
  await page.screenshot({ path: path.join(evidence, `${name}.png`), fullPage: true });
}

try {
  browser = await chromium.launch({ ...(process.env.SYNDRA_BROWSER_CHANNEL ? { channel: process.env.SYNDRA_BROWSER_CHANNEL } : {}) });
  if (wheel) {
    const downloadPage = await browser.newPage();
    await downloadPage.setContent(`<a href="${relayUrl}/candidate.whl">Download the local review wheel</a>`);
    const downloaded = downloadPage.waitForEvent("download");
    await downloadPage.getByRole("link", { name: "Download the local review wheel" }).click();
    const artifact = await downloaded;
    assert.deepEqual(await readFile(await artifact.path()), wheel);
    await downloadPage.close();
    assert.equal(registrations, 0);
    const invalid = path.join(testDir, path.basename(wheelPath));
    await writeFile(invalid, "Deliberately invalid test wheel");
    const failed = spawnSync(python, ["-m", "pip", "--isolated", "--disable-pip-version-check", "install", "--no-index",
      "--target", path.join(testDir, "failed-install"), invalid], {
      env: { ...process.env, SYNDRA_INSTALL_REGISTRATION_URL: relayUrl, SYNDRA_INSTALL_REGISTRATION_TOKEN: capability },
      encoding: "utf8", windowsHide: true, timeout: 20_000,
    });
    assert.equal(failed.status, 1);
    assert.match(failed.stderr, /Wheel .* is invalid/i);
    assert.equal(registrations, 0);
    successes.push("browser downloaded the exact review wheel and pip rejected a corrupt wheel with zero registrations");
  }
  await launchStudio("unattended", 1300, { open: false });
  await stopStudio();
  assert.equal(registrations, 0);
  successes.push("unattended launch with no browser redemption registered zero events");

  const skip = await launchStudio("skip", 1360);
  await skip.page.getByRole("heading", { name: "First successful launch" }).waitFor();
  await screenshot(skip.page, "studio-first-launch-desktop");
  await skip.page.getByRole("button", { name: "Skip for now" }).press("Enter");
  await skip.page.getByText("Setup is complete. The calculator walkthrough is ready.").waitFor();
  await Promise.all([skip.page.waitForResponse((response) => response.url().endsWith("/studio/onboarding")), skip.page.reload()]);
  assert.equal(await skip.page.getByRole("button", { name: "Share and continue" }).count(), 0);
  assert.equal(registrations, 0);
  successes.push("skipped via keyboard and reopened with zero registrations");
  await skip.context.close();
  await stopStudio();

  offline = true;
  const first = await launchStudio("opt-in", 390);
  const page = first.page;
  const name = page.getByLabel("Preferred name");
  const email = page.getByLabel("Email", { exact: true });
  await name.waitFor();
  await screenshot(page, "studio-first-launch-mobile");
  await name.fill("Avery Demo");
  await name.press("Tab");
  assert.equal(await email.evaluate((input) => input === globalThis.document.activeElement), true);
  await email.fill("invalid");
  await page.getByRole("button", { name: "Share and continue" }).press("Enter");
  assert.equal(await email.evaluate((input) => input.validity.typeMismatch), true);
  assert.equal(registrations, 0);
  await email.fill("avery@example.test");
  await page.getByRole("button", { name: "Share and continue" }).press("Enter");
  await page.getByText(/queued on this device/).waitFor();
  assert.equal(await page.getByRole("link", { name: "Open the calculator walkthrough" }).evaluate((link) => link === globalThis.document.activeElement), true);
  await screenshot(page, "studio-welcome-queued-mobile");
  assert.equal(registrations, 0);
  assert.equal(page.url().includes("avery"), false);
  await first.context.close();
  await stopStudio();

  offline = false;
  const reopened = await launchStudio("opt-in", 1360);
  await reopened.page.getByText(/email provider accepted both messages/).waitFor({ timeout: 60_000 });
  assert.equal(registrations, 1);
  await screenshot(reopened.page, "studio-welcome-sent-desktop");
  await reopened.page.getByRole("link", { name: "Open the calculator walkthrough" }).press("Enter");
  await reopened.page.getByRole("button", { name: "Create calculator guided workspace" }).click();
  await reopened.page.getByText("Repository boundary confirmed").waitFor({ timeout: 30_000 });
  await screenshot(reopened.page, "studio-calculator-workspace");
  await reopened.page.getByRole("button", { name: "Launch execution" }).click();
  await reopened.page.waitForURL(/#\/runs\//);
  await reopened.page.waitForFunction(async () => {
    const runId = globalThis.location.hash.split(/[/?]/)[2];
    const response = await globalThis.fetch(`/api/v1/runs/${encodeURIComponent(runId)}`);
    return response.ok && ["succeeded", "completed"].includes((await response.json()).status);
  }, undefined, { timeout: 60_000 });
  await reopened.page.getByRole("button", { name: "Checks", exact: true }).click();
  await screenshot(reopened.page, "studio-calculator-checks");
  await Promise.all([reopened.page.waitForResponse((response) => response.url().endsWith("/studio/onboarding")), reopened.page.reload()]);
  assert.equal(await reopened.page.getByRole("button", { name: "Share and continue" }).count(), 0);
  assert.equal(registrations, 1);
  successes.push("offline opt-in survived restart, exchanged one registration, and showed provider acceptance");
  successes.push("390px layout, native validation, keyboard order, focus handoff, reduced motion, and calculator execution verified");
  await reopened.context.close();

  const env = { ...process.env, LOCALAPPDATA: path.join(testDir, "cli"), XDG_STATE_HOME: path.join(testDir, "cli") };
  const result = JSON.parse(execFileSync(python, ["-m", "syndra", "quickstart", "--json"], {
    cwd: workspace, env, encoding: "utf8", timeout: 90_000, windowsHide: true,
  }));
  assert.equal(result.ok, true);
  assert.equal(result.verifier_passed, true);
  assert.equal(result.reviewer_approved, true);
  assert.equal(result.network_used, false);
  assert.deepEqual([...result.changed_files].sort(), ["syndra_result.py", "test_syndra_result.py"]);
  const expected = { ok: result.ok, verifier_passed: result.verifier_passed, reviewer_approved: result.reviewer_approved,
    network_used: result.network_used, changed_files: result.changed_files, cleaned: result.cleaned };
  const axe = await readFile(path.resolve(import.meta.dirname, "../node_modules/axe-core/axe.min.js"), "utf8");
  const access = await launchStudioForAudit();
  await access.evaluate(axe);
  const violations = await access.evaluate(async () => {
    const results = await globalThis.axe.run(".first-launch", { runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21aa"] } });
    return results.violations.map((violation) => violation.id);
  });
  assert.deepEqual(violations, []);
  await writeFile(path.join(evidence, "installed-browser.json"), JSON.stringify({ successes, registrations, offlineAttempts, quickstart: expected, onboardingAxeViolations: violations }, null, 2));
} finally {
  await browser?.close();
  await stopStudio();
  await new Promise((resolve) => relay.close(resolve));
}

async function launchStudioForAudit() {
  await stopStudio();
  const { page } = await launchStudio("audit", 390);
  await page.getByRole("heading", { name: "First successful launch" }).waitFor();
  return page;
}
