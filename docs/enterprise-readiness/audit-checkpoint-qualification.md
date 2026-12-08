# Native audit checkpoint comparison

Variant C compares the synchronous v1 ledger with the same ledger plus the independently witnessed v2 checkpoint worker. Both arms used application revision `82058c866279f751fe018594d2b7fe1c6d0ee2be` and harness revision `07d2d5d02663819a2b6c0972b0b4a296923a6287`. Each arm used a fresh PostgreSQL 18.6 cluster, a restricted database writer and one deterministic write stream. The checkpoint arm used a separately launched HTTPS witness, separate publish and read credentials, and a content-addressed archive directory. [Machine-readable result](evidence/architecture-audit-checkpoints.json)

The driver scheduled 192 operations per arm at 24 arrivals/s. Every transaction inserted one synthetic application record and appended its required v1 audit event. The driver verified record-to-event correspondence and the full v1 sequence after each arm. PostgreSQL ran with synchronous commit and filesystem synchronization enabled. Each arm began its measurement after one PostgreSQL checkpoint. WAL bytes are the insertion-LSN delta. Relation sizes include indexes and TOAST. [PostgreSQL measurement functions](https://www.postgresql.org/docs/18/functions-admin.html) · [PostgreSQL checkpoint semantics](https://www.postgresql.org/docs/18/sql-checkpoint.html)

## Synchronous transaction timings

All 192 operations committed with the worker off and all 192 committed with the worker running. Wall time for the write stream was 7.961 and 7.961 seconds, respectively. The enabled arm's PostgreSQL storage and WAL observations include drain through the final archive publication.

| Timing in ms | Off p50 | Off p95 | Off p99 | On p50 | On p95 | On p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| v1 append call | 0.785 | 1.070 | 2.401 | 0.771 | 1.020 | 1.447 |
| Operation through database commit acknowledgment | 2.567 | 3.955 | 4.411 | 2.464 | 3.993 | 4.341 |
| Delay relative to scheduled arrival | 0.465 | 1.069 | 1.234 | 0.443 | 1.090 | 1.371 |

| Storage change in bytes | Worker off | Worker on |
| --- | ---: | ---: |
| PostgreSQL database | 180,224 | 303,104 |
| WAL insertion delta | 362,968 | 421,736 |
| v1 audit events and indexes | 106,496 | 106,496 |
| v2 stream, proof index and publication relations | 0 | 122,880 |
| Content-addressed event archives | 0 | 109,048 |

Archive objects used 567.96 bytes per new event, including signatures and proofs. The witness SQLite file grew by 8,192 bytes in the measured interval. PostgreSQL and SQLite deltas reflect page allocations at this dataset size.

## Checkpoint and witness recovery

The worker created 13 verified publications of up to 32 events under a configured limit of 32. All 192 new events were recovered and verified from the archive. The read identity independently verified the final witness receipt against the final publication's archive.

| Publication lag from writer commit acknowledgment | Events | p50 ms | p95 ms | p99 ms |
| --- | ---: | ---: | ---: | ---: |
| All arrivals | 192 | 1333.963 | 4780.303 | 5113.415 |
| Outside the interruption backlog | 64 | 459.472 | 1000.323 | 1052.381 |
| Pending during the witness interruption | 128 | 2611.259 | 4904.305 | 5113.415 |

The harness terminated the witness after one quarter of the offered workload and restarted it with the same key, TLS port and SQLite ledger after three quarters. The break in HTTPS availability lasted 5.055 seconds. The writer committed 122 operations during that interval. The worker observed 1 unavailable attempts. From restart launch, the first recovered publication took 908.315 ms and the worker covered the prefix that had committed by HTTPS readiness in 1128.302 ms.

This single short pair measures the cost and recovery behavior of the optional checkpoint replica on a native fixture. The architecture comparison records application throughput under its separate matched traffic profiles. The v1 audit sequence and local tenant lock still govern appends in this comparison. [Checkpoint architecture and operating commands](../enterprise/audit-checkpoints.md)

```powershell
python -m scripts.enterprise_audit_checkpoint_benchmark --application 82058c866279f751fe018594d2b7fe1c6d0ee2be --events 192 --rate 24 --output audit-checkpoints.json
```
