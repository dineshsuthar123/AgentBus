import { chromium } from "@playwright/test";
import process from "node:process";
import { URL } from "node:url";

const { SYNDRA_IDENTITY_TEST_STUDIO_ORIGIN, SYNDRA_IDENTITY_TEST_ISSUER, SYNDRA_IDENTITY_TEST_TENANT,
  SYNDRA_IDENTITY_TEST_USER, SYNDRA_IDENTITY_TEST_PASSWORD, SYNDRA_IDENTITY_TEST_SAML_REALM } = process.env;

function requireLoopback(value) {
  const url = new URL(value);
  if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || url.username || url.password) {
    throw new Error("The identity fixture runner only accepts numeric loopback URLs");
  }
  return url;
}

const studio = requireLoopback(SYNDRA_IDENTITY_TEST_STUDIO_ORIGIN);
const issuer = requireLoopback(SYNDRA_IDENTITY_TEST_ISSUER);
const browser = await chromium.launch({ headless: true });
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  const facts = { pkce_s256: false, signed_in: false, saml_round_trip: false, logout: false };
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.origin !== issuer.origin) return;
    if (url.pathname === issuer.pathname + "/protocol/openid-connect/auth") {
      facts.pkce_s256 = url.searchParams.get("code_challenge_method") === "S256"
        && url.searchParams.has("code_challenge") && url.searchParams.has("nonce")
        && url.searchParams.has("state") && !url.searchParams.has("code_verifier");
    }
    if (request.method() === "POST" && url.pathname === issuer.pathname + "/broker/corporate/endpoint") {
      facts.saml_round_trip = true;
    }
  });
  await page.goto(new URL("/enterprise/", studio).href);
  await page.getByLabel("Organization ID").fill(SYNDRA_IDENTITY_TEST_TENANT);
  await page.getByRole("button", { name: "Sign in with your organization" }).click();
  if (SYNDRA_IDENTITY_TEST_SAML_REALM) {
    await page.getByRole("link", { name: "Corporate SAML" }).click();
  }
  await page.locator("#username").fill(SYNDRA_IDENTITY_TEST_USER);
  await page.locator("#password").fill(SYNDRA_IDENTITY_TEST_PASSWORD);
  await page.locator("#kc-login").click();
  await page.getByRole("heading", { name: "Command center", exact: true }).waitFor({ timeout: 20000 });

  const snapshot = await page.evaluate(async () => {
    const data = await (await globalThis.fetch("/v1/browser/session")).json();
    const status = (await globalThis.fetch("/v1/me", { headers: { "X-Syndra-CSRF": data.session.csrf_token } })).status;
    const missingProof = (await globalThis.fetch("/v1/me")).status;
    return { organization: data.session.principal.tenant_id, status, missingProof, noStorage: !globalThis.localStorage.length && !globalThis.sessionStorage.length };
  });
  if (snapshot.organization !== SYNDRA_IDENTITY_TEST_TENANT || snapshot.status !== 200
    || snapshot.missingProof !== 403 || !snapshot.noStorage || !facts.pkce_s256) {
    throw new Error("Browser identity or request proof did not match the fixture");
  }
  if (SYNDRA_IDENTITY_TEST_SAML_REALM && !facts.saml_round_trip) {
    throw new Error("The broker did not receive a SAML response from the upstream realm");
  }
  const sessionCookie = (await context.cookies(new URL("/v1/me", studio).href)).find(({ name }) => name === "syndra_browser");
  if (!sessionCookie?.httpOnly || sessionCookie.sameSite !== "Lax") throw new Error("Unexpected browser session cookie settings");
  facts.signed_in = true;
  await page.reload();
  await page.getByRole("heading", { name: "Command center", exact: true }).waitFor();
  await page.getByRole("button", { name: "Sign out" }).click();
  await page.getByRole("button", { name: "Sign in with your organization" }).waitFor();
  const revoked = await page.evaluate(async () => (await (await globalThis.fetch("/v1/browser/session")).json()).session === null);
  if (!revoked) throw new Error("The server still presented a signed-in browser");
  facts.logout = true;
  process.stdout.write(JSON.stringify(facts) + "\n");
} finally {
  await browser.close();
}
