# Local requests and recovery

A client with a fresh, authenticated connection to a schema 8 daemon may send
an optional `submission_key` with `POST /api/v1/runs`. Generate one random UUID
per intentional execution and retain the original request securely. The shell uses a [private handoff vault](../shell-connections.md) before dispatch. Keys
accept 16 to 128 ASCII letters, digits, underscores or hyphens. The daemon responds
with HTTP 202 and the run ID, status, workspace and original creation time.
Unkeyed requests retain their previous behavior and offer no deduplication.
A schema 7 daemon rejects unknown fields. Never strip a rejected key and resend.

If a response is lost, show an uncertain outcome. Send the **complete original
request** to `POST /api/v1/run-requests/resolve`. This lookup never creates or
resumes work. HTTP 200 identifies the recorded run. Read its current snapshot
and events. HTTP 404 means no matching reservation was visible at lookup time.
The request may still be in flight or the database may have been restored.
Never infer rejection from a timeout or 404. Reconnect to the correct daemon,
check history and reconcile any possible external effects before deciding
whether new work is safe.

* Every request requires current authentication. The single-user local caller
  is bound to the daemon owner, authenticated channel, configured workspace,
  state database and local policy. An authenticated Studio session and a
  parent bearer connection are separate channels. A restart requires fresh
  credentials. Client metadata cannot assert another identity.
* Repeating the create request with the same key and effective intent returns
  the original run, including a failed or interrupted run. The registry hashes
  validated defaults, canonical workspace, every requested option and metadata,
  and resolved execution settings. The key itself is absent from run metadata.
  A mismatched context or restore quarantine returns 403. Conflicting intent,
  missing lookup key or retired run returns 409. Invalid key syntax returns 422.
* SQLite commits the reservation, provisional run and event together before
  background dispatch. Only the transaction winner schedules work. The worker
  rechecks current authorization before dispatch. Restart marks unfinished
  planning failed without replay. An interrupted execution past planning may
  require independent reconciliation. This contract provides one admission
  per identity within one state database, without guaranteeing exactly-once
  external effects. Receipts survive run retirement for the life of the store.

## Recovery boundary

Stop all writers before coordinating a state and trace-object restore.
`StateStore.backup(new_path)` uses the SQLite online backup API and publishes a
quarantined snapshot at a fresh destination. Copy and verify its corresponding
trace objects while writers remain stopped. Local control run creation,
resolution and resume stay blocked on restored snapshots. With the daemon
stopped, compare independent records of approvals, revocations and effects
against the snapshot. After operator reconciliation, an offline administrator
may pass the exact `StateStore.restore_review_id()` to
`StateStore.acknowledge_restore(review_id)`. This action only clears the local
gate and dispatches nothing. Restore the original bound paths before reopening.

State predating a backup cannot prove what happened afterwards. Lost receipts
cannot be reconstructed automatically. Keep other execution paths offline
through reconciliation. This local control gate does not cover arbitrary
database copies, migration backups, direct CLI execution or Enterprise recovery.
