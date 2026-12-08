# Verify a signed audit inventory independently

Run from a source checkout with the enterprise dependencies installed. The verifier runs offline against a local copy of the content-addressed audit archive and trusted public evidence files.

Obtain the witness public registry, a saved signed checkpoint, and the SHA-256 of the exact inventory file through trusted custody independent of the archive export. The invocation covers one organization and witness stream. Repeat it for each stream in the operator's declared inventory.

Inventory version 1 lists the SHA-256 and inclusive sequence range of each version 2 archive segment. Use sequence 1 for the first segment and the saved checkpoint's tree size for the final boundary. List the segments in ascending order. The local archive stores each segment as its lowercase SHA-256 followed by `.json`. Each inventory is limited to 16 MiB and 100,000 segments.

```json
{
  "version": 1,
  "tenant_id": "example-tenant",
  "witness_stream": "audit-primary",
  "segments": [
    {
      "first_sequence": 1,
      "last_sequence": 256,
      "digest": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    }
  ]
}
```

```powershell
python -m scripts.enterprise_verify_audit_inventory --inventory inventory.json --inventory-sha256 $trustedInventoryDigest --checkpoint pinned-checkpoint.json --registry witness-keys.json --archive protected-archive
```

For freshness verification, also supply `--trusted-time` as a timezone-aware ISO 8601 timestamp obtained independently and `--max-age-seconds` as a positive integer. The verifier rejects a checkpoint signed after that reference or older than the supplied limit. The report marks freshness as unchecked when the two arguments are omitted.

The verifier checks the inventory digest, pinned checkpoint signature and stream, segment order and exact coverage, archive content addresses, receipt signatures and predecessors, and each interval's audit digest chain and consistency proof. It recomputes every leaf and compares the accumulated Merkle root at every signed boundary. The final receipt must equal the pinned checkpoint. Verification failure exits with a nonzero code.

A successful report includes any recorded `UNCERTAIN`, `UNVERIFIABLE`, or `PARTIAL_SUCCESS` actions. It reports unrecognized completion states as `UNKNOWN_OUTCOME` and permits with no recorded completion through the checkpoint as `OPEN_DISPATCH`. An open permit establishes that dispatch was authorized in the audit record. The report can contain unresolved actions even when all cryptographic checks pass.

The archive inventory is authenticated by the separately supplied digest. Its checkpoint receipts carry Ed25519 signatures. The verification establishes that the supplied intervals reproduce the pinned prefix for the declared stream. Signatures authenticate statements recorded in that prefix. Operators need separate source and target evidence for omitted streams or events, later changes, the actual effect of an action, or the operational custody and availability of the archive.

See the [checkpoint format and custody options](audit-checkpoints.md), [verifier source](../../scripts/enterprise_verify_audit_inventory.py), and [local qualification](../../tests/enterprise/test_audit_inventory.py).
