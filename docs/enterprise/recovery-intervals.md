# Recovery interval qualification

## PostgreSQL authority during DCS isolation

The existing three-member Patroni 4.1.5 fixture uses PostgreSQL 17.9, one etcd member, strict synchronous mode and one eligible standby. The application pins `remote_apply` to confirm replay on that standby. All members share one physical host. The workflow retains its existing lease, approval and effect-observation checks. [Patroni replication modes](https://patroni.readthedocs.io/en/latest/replication_modes.html) ? [PostgreSQL synchronous replication](https://www.postgresql.org/docs/17/warm-standby.html#SYNCHRONOUS-REPLICATION)

The test opens two restricted runtime connections before disconnecting the primary from its DCS network. While the old lease remains attached to the same leader and its synchronous replica remains available, a prepared operation can commit and send the invoice request. The test checks that the dispatch used its pre-established backend and that the dependent step remained queued until the verified receipt was available. For a second prepared operation the fixture withholds standby acknowledgement and cancels the backend's replication wait. It checks the resulting local marker, zero sends, and the same operation identity after promotion. A subsequent observation remains pending when an acknowledged target record is absent and the successor retained the marker. A successor without the marker can close the unused permit under the existing expiry rules.

The record includes the etcd leader, leader lease identity and synchronous membership before and during isolation and after promotion. It captures the elapsed time to target commit, promotion, and the rejected stale write. After the successor obtains synchronous replication again, the formerly active runtime attempts a fresh effect and is rejected. The successor reads the committed invoice's operation history and checks its receipt before advancing the same workflow. The fixture pauses replication peers to control acknowledgement. Patroni's watchdog is off. The evidence covers the documented single-host DCS isolation and loss of acknowledgement. [Patroni harness](../../scripts/enterprise_patroni_acceptance.py) ? [Transition test](../../tests/enterprise/test_patroni_dispatch.py)

The first extended local run reached successor reconciliation. The first receipt GET through the existing API connection pool returned HTTP 503 immediately after promotion. The fixture now allows a bounded reconnect interval for authenticated receipt and workflow reads, and records transient responses. Dispatch and transaction acknowledgement assertions remain strict. The final hosted Patroni job exercises the corrected interval. [Recovery interval evidence](../enterprise-readiness/evidence/recovery-intervals-dec8.json)

## Same-identity physical restore

The native test takes a physical base backup from a disposable PostgreSQL cluster and archives WAL through two named restore points. The first point holds the approved invoice action and the older workload credential. The second holds the independently observed receipt, credential revocation, and retained audit heads. Both restore points are later than the base backup. Both PostgreSQL restores have the original system identifier and database OID. [PostgreSQL 17 physical recovery](https://www.postgresql.org/docs/17/continuous-archiving.html)

The test keeps the target history, reviewed inventory, authority file, and receipt outside PostgreSQL data and WAL. It publishes the new quarantine incarnation, verifies the target rejects the former writer credential, and stops the original postmaster before exposing a restore. The older restore retains the stale approval and identity in its database. The runtime denies their use, and binding fails when compared with the independently retained inventory. The reviewed restore matches that inventory. The operator binds the quarantined copy and then publishes its active incarnation. The former workload credential remains rejected, and the original receipt and single invoice mutation remain intact.

The native PostgreSQL 18.6 run passed both named recoveries in 28.04 seconds. This profile uses local durability on one workstation. It exercises the documented quarantine and fencing procedure for a same-identity restore. The operator controls storage and the recovery authority file. [Recovery operator procedure](recovery-incarnation.md) ? [Physical restore test](../../tests/enterprise/test_physical_recovery.py)

Run the live Patroni test in an idle owned Docker context. Run the native restore test as a normal user with version-matched PostgreSQL tools on PATH.

```powershell
python -m scripts.enterprise_patroni_acceptance --output patroni-report.json --junit patroni-tests.xml
$env:SYNDRA_TEST_PHYSICAL_RESTORE = '1'
$env:SYNDRA_TEST_PHYSICAL_RESTORE_REPORT = 'physical-recovery-report.json'
python -m pytest tests/enterprise/test_physical_recovery.py --junitxml=physical-recovery-tests.xml
```
