# Audit retention, legal holds and independent checkpoints

An organization owner can configure the number of days that audit events remain eligible for retirement. The default is indefinite retention. Retirement removes only a bounded contiguous prefix of expired events. The API verifies an independently signed checkpoint at the last sequence in that prefix, checks every event digest and link, and refuses to cross an active legal hold. The database records the retired range and preserves its signed boundary. It also retains the checkpoint when later batches retire more events.

## Configure an independent witness

Run the witness on an operator-controlled host with separate access to its Ed25519 private key and SQLite ledger. The API accepts the witness's 32-byte raw public key encoded as standard base64 in an operator-managed JSON registry.

```json
[
  {"tenant_id": "preview-alpha", "witness_id": "records-office", "public_key": "<base64 public key>"}
]
```

Set `SYNDRA_ENTERPRISE_WITNESS_KEYS_FILE` to the registry path on the API host. With Compose, set `SYNDRA_ENTERPRISE_WITNESS_KEYS_SOURCE` to the absolute registry path and add `deploy/compose/audit-retention.override.yaml`. The registry is loaded when the API starts. Give a rotated key a new witness identity and retain the earlier public key for receipt verification.

Request a checkpoint in Enterprise Studio's **Audit ledger** or with `GET /v1/audit/anchor-challenge`. Without an explicit sequence, the endpoint selects the end of the eligible prefix when one exists, otherwise the current audit head. The request carries the tenant, sequence, and digest. Transfer it to the independent witness and sign it there.

```bash
python -m agentbus.enterprise.audit_witness \
  --tenant preview-alpha --witness-id records-office \
  --ledger /var/lib/syndra-witness/ledger.sqlite3 \
  --private-key /run/secrets/audit-witness.pem < checkpoint.json > receipt.json
```

The witness stores and signs each checkpoint in a single SQLite transaction. An exact retry returns the original receipt. A different digest at an existing sequence, a new checkpoint below its current head, and signing with a different key under an existing identity are rejected. Retain and independently back up the witness ledger. A signature proves that the witness recorded the stated checkpoint. The separate administration, private-key custody, and integrity of that witness remain operator responsibilities. [Ed25519 format and verification](https://www.rfc-editor.org/rfc/rfc8032.html)

## Operate retention

| Operation | API | Role |
| --- | --- | --- |
| Read retention boundaries | `GET /v1/audit/retention` | Owner, security admin, auditor |
| Set days or suspend retirement with `null` | `PUT /v1/audit/retention` | Owner |
| List legal holds | `GET /v1/audit/holds` | Owner, security admin, auditor |
| Create a legal hold | `POST /v1/audit/holds` | Owner, security admin |
| Release a hold | `POST /v1/audit/holds/{id}/release` | Owner, security admin |
| Request the exact digest for a sequence | `GET /v1/audit/anchor-challenge` | Owner, security admin, auditor |
| Inspect registered receipts | `GET /v1/audit/anchors` | Owner, security admin, auditor |
| Register an independently signed receipt | `POST /v1/audit/anchors` | Owner, security admin |
| Retire up to 1,000 eligible events | `POST /v1/audit/retention/sweep` | Owner |

Each hold has an inclusive first sequence, an optional inclusive last sequence, and a case reference. An open-ended hold extends to future events. The earliest hold can delay the retirement of subsequent events. Releasing a hold retains its administrative record. Keep confidential narratives in the system that owns the case. Use its opaque reference in the hold record.

Paste the signed receipt into Studio or send it as JSON to the receipt endpoint. To retire a prefix, select a registered witness and boundary in Studio or submit `{"through_sequence":123,"witness_id":"records-office"}`. Keep any required copy of the eligible events before retirement. The witness receives digests and signatures only. The application records each retirement in the database and adds it to the live audit chain.

## Verify an export

A fresh audit export with no cursor begins immediately after the last retired sequence. It reports `retired_through` and the signed `retention_anchor` alongside the effective cursor and previous digest. An explicit obsolete cursor receives HTTP 410. The export's `integrity_valid` flag tests the retained local chain. Independently validate the external receipt against the trusted key and compare it with the checkpoint held by the witness. The Python `AnchorReceipt` model and `verify_receipt` function are available in `agentbus.enterprise.audit_witness`.

The service role cannot issue an arbitrary audit delete. The elevated database function repeats the hold, age, registered-anchor, tenant, owner and batch checks. The application separately verifies the signature and actual contents of the retiring chain. [PostgreSQL function security](https://www.postgresql.org/docs/current/sql-createfunction.html)
