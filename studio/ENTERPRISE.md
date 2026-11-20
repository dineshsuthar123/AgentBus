# Enterprise Studio

Enterprise Studio is a separate React entry point for the enterprise control plane. It uses the same-origin `/v1` API and never uses local Studio credentials. The public showcase is a separate static build with `connect-src 'none'`.

## Run or build

Start a disposable enterprise control plane as described in the repository deployment guide. From this directory, install the locked JavaScript dependencies and start the loopback-only frontend.

```powershell
npm ci
$env:SYNDRA_ENTERPRISE_STUDIO_TARGET = 'http://127.0.0.1:8780'
npm run dev:enterprise
```

Open the printed URL under `/enterprise/` and enter a short-lived credential issued for this preview. The frontend holds the credential in memory until sign-out, rejection, or page reload.

`npm run build:enterprise` writes `dist/enterprise`. Serve the contents under `/enterprise/` and proxy `/v1/` to the enterprise API on the same origin. The local Studio build uses the parent `dist` directory. Build the enterprise entry after the local entry if a developer needs both artifacts in one workspace.

## Operator surfaces

- Use the command center to inspect recent actions and event counts from fetched records.
- Register and update agents and issue short-lived agent credentials with authorized roles.
- Author and publish immutable policy versions, compare named rules, and run the active policy evaluator.
- Open approval, gateway activity, and verification lenses over persisted actions. Approval binds to the exact operation displayed by the API. Connector action status and verification classification have separate fields.
- Inspect worker jobs, attempts, lease state, and digest verification results. The API advertises whether it can host untrusted execution.
- Review security alerts and open their action evidence. Inspect authorized audit ledger records and export the bounded evidence package.
- Inspect organization membership and monthly action usage with an authorized role.

The browser polls bounded collections every 15 seconds while visible. Counts and searches cover the fetched records. Server authorization controls every action and record read.

## Public showcase

`npm run build:showcase` writes `showcase-dist`, including the static enterprise walkthrough at `platform/` and its searchable documentation at `docs/enterprise-preview/`. The walkthrough labels the example as illustrative and runs in the browser. The public build links to reviewed releases and does not embed executable credentials or an enterprise connection.

## Checks

```text
npm run lint
npm test
npm run build:enterprise
npm run build:showcase
npm run test:showcase
```
