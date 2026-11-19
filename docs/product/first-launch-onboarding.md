# First successful launch and optional welcome email

The Python wheel is Syndra’s package-manager entry point. Installing with pip
can run unattended from a local wheelhouse. The `[ide]` extra supplies the
local control-plane dependencies and the prepared wheel contains Studio’s
browser assets. Pip installation and a browser-only setup preview run without
collecting contact details.

## What Syndra observes

`syndra studio` starts the loopback daemon. The browser opens Studio using a
one-time local exchange, loads the authenticated control-plane snapshot, and
calls the same-origin first-launch route. That route records the timestamp,
package version, platform, and random event ID. A single Python installation
directory has one event per OS user, shared across workspaces and upgrades.
Moving to a different Python environment creates a separate installation
identity. This is an observed local Studio launch and a private invitation.
It provides no cryptographic attestation of the client machine.

When a private invitation is configured, Studio offers name and email with an
explicit two-message consent. Users may skip and start the calculator task.
Skipping lasts for that installation. A download, a public simulation, an
unopened session, an abandoned form, or an unsuccessful launch yields no
registration. The public bundle has a `connect-src 'none'` policy.

## Production settings

Run the optional receiver on a service account behind an HTTPS reverse proxy.
It uses a dedicated SQLite database and runs its email worker alongside the
HTTP receiver. Keep the storage directory private, durable, and outside the
Syndra workspace. On Windows it inherits the account’s directory ACL. Limit
request size and rate at the proxy and leave HTTP bodies and authorization
headers out of proxy and observability logs.

| Setting | Where | Value |
| --- | --- | --- |
| `SYNDRA_INSTALL_FROM` | Receiver | Address on a verified Resend sender domain |
| `SYNDRA_INSTALL_NOTIFY_TO` | Receiver | Dinesh’s founder notification mailbox |
| `SYNDRA_INSTALL_RESEND_API_KEY` | Receiver secret store | Restricted transactional sending key |
| `SYNDRA_INSTALL_GUIDE_URL` | Receiver | HTTPS URL for `/AgentBus/docs/first-run/` or its equivalent on the approved host |
| `SYNDRA_INSTALL_HELP_URL` | Receiver | HTTPS URL for `/AgentBus/docs/troubleshooting/` or the approved support page |
| `SYNDRA_INSTALL_REGISTRATION_URL` | Privately provisioned Studio | HTTPS receiver base URL |
| `SYNDRA_INSTALL_REGISTRATION_TOKEN` | Privately provisioned Studio | A separate opaque invitation per approved installation |

Start the receiver using the same Syndra wheel with the `ide` extra. Point the
reverse proxy at the listener on loopback.

```console
python -m agentbus.onboarding.service serve --data-dir /private/syndra-onboarding --port 8765
```

Use the same directory for issuing an invitation. This command prints the
capability once. Transfer it through the private provisioning channel and load
it into the launcher’s environment without putting it into a URL or a command
argument. Keep that environment available when restarting Studio to finish a
pending registration. The receiver stores only the token hash. An invitation
expires after seven days and is bound to its first accepted event. The receiver
rejects browser-origin requests and requires the capability for both registration
and receipt status. This keeps issuance under owner control and caps one
invitation at a founder message and one welcome message.

```console
python -m agentbus.onboarding.service issue --data-dir /private/syndra-onboarding
```

## Queue, privacy, and delivery

- The local outbox lives at `%LOCALAPPDATA%\Syndra\onboarding\<installation>`
  on Windows and under `$XDG_STATE_HOME/syndra/onboarding/<installation>` on
  Linux, with `~/.local/state` as the fallback. SQLite schema version 1 creates
  the queue on demand. Neither the runtime state nor graph schema needs a
  migration.
- While Studio is open it retries when the receiver is reachable. Reopening
  continues a pending registration. Contact fields are cleared after the
  receiver accepts the registration or when Studio processes the queue after
  the seven-day deadline. A powered-off or unused installation processes expiry
  at its next authenticated launch. Minimal local metadata remains for
  deduplication.
- The receiver inserts both delivery jobs and binds the invitation in one
  SQLite transaction. The worker claims each job separately. It clears the
  rendered message when the provider accepts it or the job becomes
  unconfirmed. The worker drops expired events and unused invitations. Receipt
  state remains available until seven days after the observed launch.
- Transient failures and ambiguous responses reuse the same per-message Resend
  idempotency key and immutable payload. Automatic send attempts stop 23 hours
  after the first claim, within Resend’s documented 24-hour key window. An
  unresolved outcome becomes `unconfirmed`. Look up the original provider
  attempt if it needs investigation. Avoid replaying a job under a new key.
  [Resend idempotency reference](https://resend.com/changelog/idempotency-keys)
- In Studio, the initial thank-you says when delivery is queued locally or at
  the receiver. Provider acceptance is shown separately from queueing. Inbox
  delivery depends on the recipient and mail provider. Consent covers these
  two transactional emails only.

## Review locally

From `studio`, build the independent static preview and serve it on loopback.
The landing page is `/AgentBus/` and the docs entry point is `/AgentBus/docs/`.
Each guide is a static deep link and includes readable HTML before JavaScript
loads.

```console
npm run build:showcase
npx vite preview --config vite.showcase.config.ts --host 127.0.0.1 --port 4173
```

Run the receiver tests with `python -m pytest tests/test_onboarding.py`. To add
the installed-wheel browser test, set `SYNDRA_ONBOARDING_WHEEL_PYTHON` to the
absolute Python executable from a freshly installed wheel and
`SYNDRA_ONBOARDING_EVIDENCE` to a writable local directory. The test starts its
own loopback receiver and mail catcher and emits fictional HTML and text
messages. Set `SYNDRA_ONBOARDING_WHEEL_PATH` to the original wheel to include
the browser download and corrupt-install checks. Playwright must have a local Chromium browser available. Use
`SYNDRA_BROWSER_CHANNEL=msedge` where Edge is the installed test browser.
