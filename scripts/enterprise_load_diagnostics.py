"""Bounded, parameter-free diagnostics for the disposable Enterprise load fixture."""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from scripts.enterprise_ha_load_summary import DRIVER_MISSES, REFUSALS

# Never copy SQL text into the diagnostics, even for normalized statements.
OPERATION = """CASE
    WHEN query ILIKE '%WITH capacity AS%next_job AS%' THEN 'claim'
    WHEN query ILIKE '%SELECT audit_sequence, audit_digest FROM organizations%' THEN 'audit_lock'
    WHEN query ILIKE '%SELECT * FROM organizations%FOR UPDATE%' THEN 'organization_lock'
    WHEN query ILIKE '%WITH appended AS%INSERT INTO audit_events%' THEN 'audit_append'
    WHEN query ILIKE '%FROM organizations%FOR KEY SHARE%' THEN 'organization_share'
    WHEN query ILIKE '%UPDATE agents SET last_seen_at%' THEN 'agent_seen'
    WHEN query ILIKE '%INSERT INTO monthly_usage%' THEN 'action_quota'
    WHEN query ILIKE '%account_gateway_request(%' THEN 'gateway_quota'
    WHEN query ILIKE '%INSERT INTO dispatch_budget_meter%' THEN 'dispatch_budget'
    WHEN query ILIKE '%FOR UPDATE%' AND query ILIKE '%FROM actions%' THEN 'action_lock'
    WHEN query ILIKE '%SELECT EXISTS (%runtime_jobs%runtime_workflow_runs%AS pending%' THEN 'availability_hint'
    WHEN query ILIKE '%UPDATE runtime_jobs%' THEN 'runtime_update'
    WHEN query ILIKE '%WITH ineligible AS%' THEN 'ineligible'
    WHEN query ILIKE '%COMMIT%' THEN 'commit_or_settings'
    ELSE 'other' END"""


def observe_database(dsn, stop, start, rows, errors):
    """Sample only the disposable DB's restricted role and only active wait chains."""
    query = f"""
        SELECT pid, query_id::text AS query_id, {OPERATION} AS operation,
               wait_event_type, wait_event,
               CASE WHEN wait_event_type = 'Lock' THEN pg_blocking_pids(pid)
                    ELSE ARRAY[]::integer[] END AS blockers,
               round(1000 * extract(epoch FROM clock_timestamp() - xact_start))::bigint AS transaction_ms
          FROM pg_stat_activity
         WHERE datname = current_database() AND usename = 'syndra_enterprise_service'
           AND state <> 'idle' ORDER BY pid LIMIT 64
    """
    try:
        with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as db:
            db.execute("SET statement_timeout = '1500ms'")
            while not stop.is_set() and len(rows) < 1_440:
                now = time.monotonic()
                began = time.perf_counter()
                active = db.execute(query).fetchall()
                # Cumulative acknowledgement lag observed at the primary.
                # Keep idle NULLs distinct from measured zero delay.
                replication = db.execute("""
                    SELECT application_name AS member, sync_state,
                           round(1000 * extract(epoch FROM write_lag))::bigint AS write_ms,
                           round(1000 * extract(epoch FROM flush_lag))::bigint AS flush_ms,
                           round(1000 * extract(epoch FROM replay_lag))::bigint AS replay_ms,
                           (sent_lsn - write_lsn)::bigint AS sent_not_written_bytes,
                           (write_lsn - flush_lsn)::bigint AS written_not_flushed_bytes,
                           (flush_lsn - replay_lsn)::bigint AS flushed_not_replayed_bytes
                    FROM pg_stat_replication WHERE application_name IN ('pg1', 'pg2', 'pg3')
                    ORDER BY application_name LIMIT 2
                """).fetchall()
                # The PIDs allow reconstructing the sampled blocking graph, not a
                # claim of exact lock durations or a causal attribution per offer.
                waiting = [r for r in active if r["blockers"] or r["wait_event"] == "SyncRep"]
                blockers = {pid for r in waiting for pid in r["blockers"]}
                rows.append({
                    "at_s": round(now - start, 3), "active": len(active),
                    "observed_ms": round((time.perf_counter() - began) * 1_000, 3),
                    "chain": [r for r in active if r in waiting or r["pid"] in blockers],
                    "replication": replication,
                    "waits": dict(Counter(r["wait_event"] for r in active if r["wait_event"] in {
                        "WalSync", "WALSync", "WALWrite", "WalWrite", "SyncRep",
                    })),
                })
                stop.wait(0.5)
    except psycopg.Error as error:
        errors.append("database_sampler:" + type(error).__name__)


def statement_metrics(conn):
    # pg_stat_statements.queryid is opaque and only comparable within a
    # compatible PostgreSQL deployment. Do not print any SQL or literals.
    return conn.execute(f"""
        SELECT queryid::text AS query_id, {OPERATION} AS operation,
               calls, total_exec_time, rows, wal_bytes::bigint AS wal_bytes,
               shared_blk_read_time, shared_blk_write_time
          FROM pg_stat_statements
         WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
           AND userid = 'syndra_enterprise_service'::regrole
         ORDER BY total_exec_time DESC LIMIT 256
    """).fetchall()


def checkpoint_starts(log, measurement):
    """Docker's UTC log timestamps are receipt times, with explicit measurement bounds."""
    start = measurement["start_epoch_s"]
    end = measurement["end_epoch_s"]
    observed = []
    for line in log.splitlines():
        match = re.search(r"(\d{4}-\d{2}-\d{2}T[0-9:.]+Z).*checkpoint starting: time\b", line)
        if match:
            stamp = match[1]
            epoch = datetime.fromisoformat(stamp).timestamp()
            observed.append({"timestamp": stamp, "at_s": round(epoch - start, 6), "inside": start < epoch < end})
    return {"schema": 2, "clock": "primary Docker log UTC receipt of timed checkpoint start",
            "starts": observed, "inside": sum(row["inside"] for row in observed)}


def category(outcome, latency, unresolved, deadline):
    if unresolved:
        return "unresolved_effect"
    if outcome in {"ok", "expected_policy_denial"}:
        return "timely_correct" if latency <= deadline else "late_correct"
    if outcome in REFUSALS:
        return "explicit_refusal"
    if outcome in DRIVER_MISSES:
        return "driver_miss"
    return "other_failure"


def reconcile_offers(timeline, segments, deadline, duration, rate):
    """Recompute mutually exclusive outcomes from measured offers, by segment and second."""
    totals = defaultdict(Counter)
    outcomes = defaultdict(Counter)
    seconds = defaultdict(Counter)
    ticks = set()
    for tick, tenant, kind, outcome, latency, unresolved, delay in timeline:
        if (type(tick) is not int or not 0 <= tick < duration * 1_000_000
                or type(latency) is not int or latency < 0 or type(unresolved) is not bool
                or (delay is not None and (type(delay) is not int or delay < 0))):
            raise ValueError("Invalid offer observation")
        if rate is not None:
            slot = round(tick * rate / 1_000_000)
            if slot in ticks or abs(tick - slot * 1_000_000 / rate) > 1:
                raise ValueError("Invalid open-loop offer slot")
            ticks.add(slot)
        label = category(outcome, latency, unresolved, deadline)
        key = tenant, kind
        totals[key].update(["offered", label])
        outcomes[key][outcome] += 1
        seconds[tick // 1_000_000][label] += 1
    if rate is not None and ticks != set(range(duration * rate)):
        raise ValueError("Missing open-loop observations")
    if set(totals) != {(s["tenant"], s["operation"]) for s in segments}:
        raise ValueError("Offer segments do not match")
    for segment in segments:
        key = segment["tenant"], segment["operation"]
        if (totals[key] != Counter(segment["accounting"]) or outcomes[key] != Counter(segment["outcomes"])):
            raise ValueError("Offer outcomes do not reconcile")
    return [{"second": second, **counts} for second, counts in sorted(seconds.items())]
