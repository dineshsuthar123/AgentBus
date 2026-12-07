# Recovery incarnation and restore quarantine

Migration 036 adds an operator-owned binding for the database deployment. The binding stores the process incarnation, PostgreSQL system identifier, database OID, and retained review digest. The runtime role can use a narrow read-only function to inspect the binding. The privileged operator command is the writer. Existing databases enter the profile when an operator binds them after applying the migration. [Migration](../../agentbus/enterprise/migrations/036_recovery_incarnation.sql) · [PostgreSQL control data](https://www.postgresql.org/docs/17/functions-info.html#FUNCTIONS-INFO-CONTROLDATA)

The application reads the binding as part of each restricted tenant transaction's setup. The protected operator file and the process's configured incarnation must agree with the live database and an active binding. Quarantine, missing authority, an affected database's missing runtime configuration, a different physical identifier, and an old process incarnation deny tenant requests. The API keeps a liveness endpoint available. Readiness and authenticated authority operations remain unavailable while the gate is closed. Workers refuse to start if readiness is denied. A blocked worker can be restarted with the current configuration after activation. [Runtime gate](../../agentbus/enterprise/recovery_gate.py)

## Operator and target boundaries

Before enrolling an existing database or bringing up a recovered writer, run the cutover as an authenticated management operation outside client workloads. The administration role needs access to PostgreSQL control data, tenant audit heads, and the restricted recovery binding. The database owner, file publisher, host administrator, and target credential administrator are trusted and separately authorized. Keep the service database credential inside the trusted runtime. Store the operator authority directory outside PostgreSQL backups. Give runtime processes read access and give only the authorized publisher write access. Atomically replace the file at its stable location so running processes observe changes. Ensure the platform propagates that replacement to all readers. Rotate or revoke the old target writer credential, close the old network egress path, and stop or cut database access for former writers and older binaries before opening the successor. Keep the independent observer credential distinct. [PostgreSQL function security](https://www.postgresql.org/docs/17/perm-functions.html)

An original app process can be reachable while the authority file closes access under a supported shared mount. A process that already crossed a durable dispatch marker can still try the target. The target's credential or recipient fence determines whether it can accept the old request. An old request accepted before that fence can commit later and must be reconciled. A target that cannot fence former writers cannot be safely reactivated by this procedure until an independent network fence and in-flight reconciliation are established.

Physical PostgreSQL recovery can retain the same system and database identifiers. Publish quarantine before attaching any recovered copy, including a same-identity point-in-time restore. A PostgreSQL identifier identifies an origin and can distinguish an ordinary logical restore. The operator transition, target fence, and independently retained evidence establish legal ownership and history freshness. PostgreSQL pre-restore snapshots from the legacy unbound profile require explicit enrollment or a separate denied-dispatch deployment. [PostgreSQL PITR and timelines](https://www.postgresql.org/docs/17/continuous-archiving.html)

## Bind a reviewed database

1. Migrate the recovered database and keep its runtime isolated. Reconcile independent audit coverage, target commits and receipts, revocations, consumed approvals, budget reservations including uncertain holds, and tenant placement. Account for each gap after the last retained checkpoint. If current authority and operation histories remain unresolved, leave the database quarantined.
2. Retain authoritative tenant audit heads independently after fencing source writers. Match the complete tenant inventory and retain the cutover review and independent evidence outside the recovered database. Reading heads from the restored database is useful for comparison. Only the independently retained inventory can authorize a cutover.
3. Use the database administrator's environment to inspect the recovered database's physical identifiers. Set the protected authority file to a fresh incarnation, `state: "quarantined"`, and the inspected identifiers.

```powershell
python -m agentbus.enterprise.recovery_gate inspect
```

An authority record contains these fields. This example uses an illustrative incarnation and database identity.

```json
{
  "version": 1,
  "incarnation": "f451e520febf46c8a70d945d96a362245",
  "state": "quarantined",
  "system_identifier": "7790513080131087325",
  "database_oid": 16386
}
```

The independent review file declares `version: 1`, the same `incarnation`, the `tenant_heads` object indexed by tenant ID with exact `sequence` and `digest` fields, and the `cutover_review_sha256` of the externally retained review. Keep the review private to the management path. The gate checks the full head inventory and links its digest and the review digest in each tenant's audit chain. The operator verifies the underlying target and authority evidence.

```powershell
python -m agentbus.enterprise.recovery_gate bind --authority authority.json --review retained-review.json
```

Set `SYNDRA_ENTERPRISE_DB_DURABILITY=remote_apply` in the operator environment for a synchronous HA bind, matching the runtime profile. The local profile uses `local` and waits for a primary-local WAL flush. Give the bind a dedicated idle database connection. An enclosing transaction or pipeline is rejected because the operator needs confirmation of this top-level commit. [PostgreSQL 17 synchronous replication](https://www.postgresql.org/docs/17/warm-standby.html#SYNCHRONOUS-REPLICATION)

The bind locks management state during the cutover. It writes the new binding and its required tenant audit events atomically. An identical retry preserves the incarnation, database identity and review digest, and adds no audit event. It writes a new WAL-logged version of the binding row, so successful synchronous commit confirms replay through the original binding. A cancelled or unconfirmed commit exits unsuccessfully without printing a success document. Rows visible on the primary can still be unconfirmed. [Patroni replication modes](https://patroni.readthedocs.io/en/latest/replication_modes.html)

Keep the separately retained reviews and authority file outside the PostgreSQL transaction. The binding command leaves the file quarantined on every outcome. Keep it quarantined until the selected durability level is confirmed and the old writer fences are verified. Then atomically publish `active` and start processes using the exact selected incarnation. Use a fresh incarnation for each recovery transition.

For the local Compose profile, pass an operator-selected absolute `SYNDRA_RECOVERY_AUTHORITY_DIRECTORY` with `authority.json` and the approved `SYNDRA_ENTERPRISE_DEPLOYMENT_INCARNATION`. Add `deploy/compose/recovery.override.yaml` after the base Compose definition. It mounts the directory read-only for the API and default worker. Give each additional runtime that accesses the enrolled database the equivalent protected mount and launch identity. Do not depend on a per-pod copy that can outlive the old authority or be rolled back alongside PostgreSQL. [Compose recovery profile](../../deploy/compose/recovery.override.yaml)

## Independent local qualification

The restricted PostgreSQL test takes a native backup of an approved invoice write and its active workload credential. It commits and independently verifies the invoice, revokes the credential, and restores the stale backup while retaining the target and post-revocation evidence. The copied approval and credential are deliberately still present in the restored records. The gate refuses both, refuses a bind against the newer independent inventory, and preserves the single target mutation. A second restore containing the reviewed current history activates and still rejects the revoked credential. Its receipt matches the original evidence. The former process remains reachable, with tenant authority blocked after cutover.

A separate test suspends the owned sender process after its committed marker while a successor gets the naturally expired observation lease. Revocation at the synthetic target rejects the delayed request. Independent SQLite history contains no effect for that operation, and the stale process cannot release the successor's durable observation lease. The existing outbox retains the same identity and an unresolved outcome when the normal protocol lacks authoritative evidence of absence. [PostgreSQL and process tests](../../tests/enterprise/test_recovery_gate.py)

The finite TLC model has two cells, two distinct operation identities, a single ownership cutover, and separate target fencing. Commit acknowledgment can be lost after a reservation. A response can be lost after target acceptance. The model permits an already granted call to reach the old target before its credential fence and checks that old authority cannot be reactivated by a stale restore. TLC 2.19 explored 839 distinct normal states. Four deliberate faults produced counterexamples. The model checks its finite state space and relies on the declared target behavior. [Restore and ownership model](../../formal/enterprise/RestoreOwnership.tla) · [Model-checking evidence](../enterprise-readiness/evidence/campaign-restore-tlc.json)

The native fixture requires disposable PostgreSQL administrator and restricted application DSNs and native `pg_dump` and `pg_restore` on the path. [Native qualification evidence](../enterprise-readiness/evidence/campaign-restore-native.json)

```powershell
python -m pytest tests/enterprise/test_recovery_gate.py tests/enterprise/test_external_effects.py tests/enterprise/test_schema_readiness.py
python formal/enterprise/run_models.py --model RestoreOwnership --jar .tmp/tla2tools.jar --output restore-ownership-tlc.json
```

The Patroni acceptance runner also exercises recovery binding. It pauses acknowledgement, cancels the initial bind and an identical retry, then restores acknowledgement and checks the final write and audit event on the eligible standby. The runtime stays quarantined until a separate operator activation. [Binding regression](../../tests/enterprise/test_patroni_recovery_binding.py) ? [Patroni fixture](postgresql-dispatch-ha.md)
