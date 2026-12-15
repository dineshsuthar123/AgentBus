# Shell connections and recovery

## Trusted local workspace

Install the `shell` extra. Run `syndra shell --workspace "path to repository"`.
Inspect `about`, then use `trust` and confirm only after checking the location.
`--trust` makes that choice at launch. The shell verifies the resolved workspace
before starting its own isolated Python child. The daemon uses the existing
[local API](control-plane.md) and [security controls](daemon-security.md).

The parent passes resolved configuration over an anonymous stdin pipe. The
child reads one bounded JSON document and gives subprocesses a null stdin.
Only a non-inheritable descriptor observes parent disconnection. The child
sends its random session credential once on its private startup stdout pipe.
The parent checks the expected daemon ID, registry path, actual process start
and executable identity, numeric loopback address, port, protocol, version and
database. Windows virtual environment launchers can have a separate PID.
The authenticated info response must match the pinned daemon. Discovery
files carry no bearer and cannot authorize a connection. Shell owners using
the same registry directory acquire a per-database OS lock before starting
the server. Other launch methods and alternate registry locations require
operator coordination. Never start competing servers on the same state.

- **Detach** suspends operations. Use `reconnect` in that shell to revalidate
  the same session, then `timeline` for a selected run. A stale session rejects
  mutations. Refresh an approval before confirming. The client reads the exact
  current request again and the daemon checks its revision and authority.
- **Cancel** requests backend cancellation. Inspect final state and retained
  changes. Already issued operations can complete after the request.
- **Quit or terminal close** releases the parent pipe. The daemon exits after active work finishes. A second client does not extend that lifetime.
- **Fresh terminal** on the same computer and account, installed version and resolved workspace can use `attach`. Inspect the exact trust request before typing the code. This only connects to a live matching owner. If it retired, start a new owner with `trust`. No alternate daemon is launched by attach. Use `runs` then `open RUN` to inspect accepted work.
- **Interrupted request** is written before dispatch into a private, single-outstanding-request vault. The vault preserves the full original intent and operation key until a positive receipt or definitive rejection. After reconnect use `resolve` to perform the authenticated, policy-bound lookup. Unknown, corrupt, quarantined or changed state requires operator reconciliation of history, audit and independent effects. Do not clear the vault or send another request to guess the outcome. Contact the state owner if no receipt can be recovered. See [request receipts](reference/local-run-requests.md).

### Credential custody

Only trust repositories, extensions and processes you would allow to act as your user. The security boundary is the OS account. Host administrators, malware and other processes running as that account can impersonate the user. Keep home and state directories local, access-controlled and outside repositories and sync services.

The application vault under `~/.syndra-handoff` is separate from registry, history, logs, cursor and source. On Windows the private records use [current-user DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) with UI disabled under the private user profile. On Linux contents are unencrypted under owner-only directories (0700) and files (0600). Protect disks and backups accordingly. Private records can contain the original task. Never include the vault in a support bundle. Atomic replacement, OS locking and durable writes prevent concurrent reuse of the outstanding slot. Credentials are keyed to an individual daemon. PID, executable and process start, workspace, database, loopback address, registry, version and protocol must match before authentication. A fresh authenticated info response pins that identity again. Discovery alone never authorizes a request.

The owner can review `revoke-attach` to remove the lease and block cooperating peers on subsequent requests. In-flight work can finish. This cannot recall a copied token from a compromised process. Shut down the owner, fence other writers and confirm retirement to invalidate the underlying bearer. Each new daemon generates a new one. Graceful exit removes the lease. An abrupt daemon crash may leave an orphan that cannot match a replacement process. Remove an orphan only after verifying retirement. Preserve any pending request across restart.

### Live timeline and controls

A dashboard read runs in a separate presentation copy. A slow response cannot replace a newer cancellation review. Only one read is active, and consequential operations remain serialized. Use `cancel REASON`, check the exact run revision and enter the confirmation code. Acknowledgment records a request. Follow `timeline` to termination, then reconcile `changes`, `diff`, `invocations` and target receipts.

An authenticated timeline takes a finite SSE page every 350 ms when following, with one request in flight. A page has up to 100 new events plus a verified anchor. The server signals the end of a finite page. Legacy streaming clients retain continuous SSE. The display groups the latest 80 events, shows cursor, newest event age and a catch-up warning for full pages. Private per-view cursors store a sequence and event digest only. A missing or changed anchor causes a visible gap and a fresh retained page. Interleaved IDs from unrelated runs are valid. Use `audit` and `report` for retained records. A cursor grants no authority.

## Enterprise human access

```text
syndra shell --profile enterprise --server https://enterprise.example.org --tenant example --project payments --environment staging
```

Use a dedicated human access token at the masked prompt. Obtain a short-lived
OAuth access token with the deployment's API audience and `syndra:api` scope
from the authorized issuer. The server performs signature and membership
verification. Only a preview deployment accepts its organization-bound
synthetic human bearer. The local daemon token format is rejected before any
remote connection. Do not include a token in arguments, config or history.

The shell requires HTTPS, host certificate verification through platform trust,
a fixed origin without path, userinfo, query or fragment, `/v1/me`, and the
Syndra Enterprise OpenAPI document at `/openapi.json`. No redirects, proxy
environment, cookies, token refresh or automatic retries are used. Expiry,
revocation, a different principal or role, or a tenant mismatch require fresh
authentication. An agent identity cannot assume the human session.

Capabilities report recognized advertised methods. The server authorizes each
request. Lists and audit data can cover the entire authorized organization.
The selected project and environment constrain approval decisions through the
current agent record. Approval requires the exact pending action, independent
human, reason, current approval chain and a fresh read before request.
Lockdown and recovery affect the **entire organization**. The existing
lockdown endpoint has no conditional update version. Coordinate administrators
and verify current state after a response loss. Never resend an uncertain
effect based on a timeout.

Run `python -m pytest tests/test_shell_clients.py tests/test_control_lifecycle.py`
for the loopback daemon, replay, approval and transport regressions. The
Enterprise response fixtures exercise client checks. A real identity provider,
deployment, independent operators and network controls require separate
deployment qualification.
