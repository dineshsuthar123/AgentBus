# Decision to avoid locking idle organizations

This decision applies to Enterprise database workers. It changes no permit, audit ordering, pool size, lease, isolation, admission limit or replication setting.

## Evidence and hypothesis

In the single-host degraded fixture alpha sends only east connector requests. Workers iterate alpha, beta and gamma. A worker formerly acquired an exclusive organization row lock before finding that alpha had no runnable jobs. The same row is part of live authorization and the mandatory audit chain. During a pilot with fixed admission and PostgreSQL 17.9 remote_apply, a partial worker log showed 1,255 empty claims and 53 successful claims. The empty claims collectively spent 14.74 seconds in organization lock acquisition. That is cumulative worker time and includes the database query. It does not establish causal contribution to a particular missed deadline.

A competing explanation is shared storage. A wait sample 200.235 seconds into that pilot showed the organization lock query waiting on a transaction blocked behind a WAL flush. Synchronous replication can also extend a transaction through replay on the standby. The fixture samples edges and transaction ages, never query parameters. See [PostgreSQL 17 synchronous replication](https://www.postgresql.org/docs/17/warm-standby.html), [wait events](https://www.postgresql.org/docs/17/monitoring-stats.html), [blocking PIDs](https://www.postgresql.org/docs/17/functions-info.html) and [statement identifiers](https://www.postgresql.org/docs/17/pgstatstatements.html).

## Decision

Within the existing restricted, recovery-gated transaction, ask whether any queued or running job exists for the tenant, or any running workflow still needs a stop check. Existing indexes cover job status and active workflows. A negative answer returns no claim. The query intentionally includes paused workflows, future jobs, other pools and unexpired leases. The cost is one extra read when there is work.

A positive answer still takes the same organization lock. All authoritative SQL, live requester and vote checks, expiry processing, quotas, fencing, dispatch, cancellation, and audit writes execute unchanged. Nothing observed by the hint becomes a dispatch permit. Never use it to skip the recovery gate or outbox reconciliation. A concurrent enqueue after a negative snapshot remains discoverable by the existing notification and bounded polling loop.

## Verification and rollback

The runtime tests hold the empty tenant's row locked and verify an idle poll still completes, then enqueue work for the next poll. Another test cancels a job between hint and lock. The worker must observe cancellation. Database-backed tests cover paused and expired work, foreign tenants, exact approvals, retries, stale workers, restore quarantine and the authority kernel.

Compare the instrumented baseline and this single change with all other stages, images, limits and sample settings held equal. Keep failed runs, observation overhead, competing load, final backlog and raw per-tenant distributions. Treat a drop in lock occupancy separately from improvement in offered goodput. Roll back the worker code if active-tenant throughput regresses or authoritative behavior diverges. There is no schema migration or stored hint to undo.
