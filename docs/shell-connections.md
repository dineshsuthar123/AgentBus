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
- **Quit or terminal close** forgets session credentials. Parent EOF tells the
  private daemon to exit once active runs and replays finish. `shutdown` also
  waits briefly for this to happen. Neither kills active work. A pending
  approval can remain durable after its worker stops. Open a new shell on the
  same state to inspect and explicitly resume eligible work.
- **Lost response** requires reconciliation. Use `resolve` in the same shell
  with the original in-memory [submission](reference/local-submissions.md).
  It never dispatches. After losing the whole terminal, check `runs`, audit
  history and existing effects before any new submission.

Credentials are session-only. A different terminal cannot take over a running
private daemon. Return to the original session or wait for it to exit after
its work finishes. Use `syndra daemon status` to inspect registrations. Verify
active work independently before any explicit administrative stop.

Each event refresh reads at most 100 new events. A private local cursor under
`~/.syndra/shell/cursors` contains only a sequence number and an event hash.
The filename hashes database path and run ID. Replay includes the anchor, so
interleaved global IDs from unrelated runs do not imply event loss. A changed,
missing or corrupt anchor triggers a history-gap warning and a fresh retained
page. The current run and approvals come from authenticated snapshots. The
cursor is a presentation hint, never a durable audit record. Use `timeline`
again for more new events and inspect `audit` and `report` for retained facts.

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
human, reason, current approval chain and a fresh read before submission.
Lockdown and recovery affect the **entire organization**. The existing
lockdown endpoint has no conditional update version. Coordinate administrators
and verify current state after a response loss. Never resend an uncertain
effect based on a timeout.

Run `python -m pytest tests/test_shell_clients.py tests/test_control_lifecycle.py`
for the loopback daemon, replay, approval and transport regressions. The
Enterprise response fixtures exercise client checks. A real identity provider,
deployment, independent operators and network controls require separate
deployment qualification.
