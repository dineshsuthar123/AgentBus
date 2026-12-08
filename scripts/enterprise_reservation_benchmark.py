"""Compare ordinary hard reservations and static escrow rights on owned PostgreSQL."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from math import ceil
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agentbus.repair.integration.testing import disposable_postgres

TOKEN_COST = 3
MONEY_COST = 7

RESERVE = """
    WITH accepted AS (
        UPDATE reservation_bench.rights
        SET held_tokens = held_tokens + %(tokens)s, held_money = held_money + %(money)s
        WHERE shard = %(shard)s AND held_tokens + %(tokens)s <= token_limit
          AND held_money + %(money)s <= money_limit
        RETURNING shard
    )
    INSERT INTO reservation_bench.intents (request_id, shard)
    SELECT %(request)s, shard FROM accepted
    RETURNING request_id
"""


def _percentiles(seconds: list[float]) -> dict[str, float] | None:
    if not seconds:
        return None
    samples = sorted(seconds)
    return {
        f"p{quantile}": round(1000 * samples[ceil(len(samples) * quantile / 100) - 1], 3)
        for quantile in (50, 95, 99, 99.9)
    }


def _prepare(conn) -> str:
    conn.execute("""
        CREATE SCHEMA reservation_bench;
        CREATE TABLE reservation_bench.rights (
            shard integer PRIMARY KEY,
            token_limit integer NOT NULL,
            money_limit integer NOT NULL,
            held_tokens integer NOT NULL DEFAULT 0 CHECK (held_tokens BETWEEN 0 AND token_limit),
            held_money integer NOT NULL DEFAULT 0 CHECK (held_money BETWEEN 0 AND money_limit)
        );
        CREATE TABLE reservation_bench.intents (
            request_id bigint PRIMARY KEY,
            shard integer NOT NULL REFERENCES reservation_bench.rights(shard)
        );
        GRANT USAGE ON SCHEMA reservation_bench TO syndra_bench_reservation;
        GRANT SELECT, UPDATE (held_tokens, held_money) ON reservation_bench.rights TO syndra_bench_reservation;
        GRANT SELECT, INSERT ON reservation_bench.intents TO syndra_bench_reservation;
    """)
    return conn.execute("SHOW server_version").fetchone()[0]


def _run(conn, service, *, mode: str, rights_shards: int, workers: int, per_worker: int, slots: int) -> dict:
    conn.execute("TRUNCATE reservation_bench.intents, reservation_bench.rights")
    limit = slots // rights_shards
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO reservation_bench.rights (shard, token_limit, money_limit) VALUES (%s, %s, %s)",
            [(index, TOKEN_COST * limit, MONEY_COST * limit) for index in range(rights_shards)],
        )
    started: list[float] = []
    at_gate = Barrier(workers + 1, action=lambda: started.append(perf_counter()), timeout=20)

    def request_batch(worker):
        elapsed = {True: [], False: []}
        shard = worker % rights_shards if mode == "escrow_balanced" else 0
        with psycopg.connect(service, autocommit=True, connect_timeout=4) as db:
            db.execute("SET statement_timeout = '5s'")
            at_gate.wait()
            for offset in range(per_worker):
                begin = perf_counter()
                accepted = db.execute(RESERVE, {
                    "tokens": TOKEN_COST, "money": MONEY_COST, "shard": shard,
                    "request": worker * per_worker + offset,
                }).fetchone() is not None
                elapsed[accepted].append(perf_counter() - begin)
        return elapsed

    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending = [executor.submit(request_batch, worker) for worker in range(workers)]
        at_gate.wait()
        batches = [job.result() for job in pending]
        duration = perf_counter() - started[0]
    accepted = [sample for batch in batches for sample in batch[True]]
    refused = [sample for batch in batches for sample in batch[False]]
    rows = conn.execute("""
        SELECT r.shard, r.held_tokens, r.held_money, count(i.request_id)
        FROM reservation_bench.rights r
        LEFT JOIN reservation_bench.intents i ON r.shard = i.shard
        GROUP BY r.shard ORDER BY r.shard
    """).fetchall()
    for _, held_tokens, held_money, total in rows:
        assert held_tokens == TOKEN_COST * total and held_money == MONEY_COST * total and total <= limit
    assert sum(row[3] for row in rows) == len(accepted) <= slots
    assert len(accepted) + len(refused) == workers * per_worker
    return {
        "mode": mode,
        "accepted": len(accepted),
        "refused": len(refused),
        "elapsed_seconds": round(duration, 3),
        "accepted_per_second": round(len(accepted) / duration, 3),
        "accepted_latency_ms": _percentiles(accepted),
        "refusal_latency_ms": _percentiles(refused),
        "reserved_by_shard": [row[3] for row in rows],
        "unused_slots": slots - len(accepted),
        "rights_conserved": True,
    }


def benchmark(workers: int, per_worker: int, slots: int, shards: int) -> dict:
    began = datetime.now(timezone.utc)
    with TemporaryDirectory(prefix="syndra-reservation-") as scratch, disposable_postgres(scratch) as (dsn, _):
        admin_config = conninfo_to_dict(dsn)
        admin_config.pop("passfile")
        password = token_urlsafe(32)
        service = make_conninfo(**{**admin_config, "user": "syndra_bench_reservation", "password": password})
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE ROLE syndra_bench_reservation LOGIN PASSWORD {}").format(sql.Literal(password)))
            version = _prepare(conn)
            results = [
                _run(conn, service, mode=mode, rights_shards=pool_count,
                     workers=workers, per_worker=per_worker, slots=slots)
                for mode, pool_count in (("ordinary", 1), ("escrow_balanced", shards), ("escrow_skewed", shards))
            ]
    return {
        "started_at": began.isoformat(),
        "closed_loop_workers": workers,
        "requests_per_worker": per_worker,
        "postgresql": version,
        "budget_slots": slots,
        "token_cost": TOKEN_COST,
        "money_cost": MONEY_COST,
        "escrow_shards": shards,
        "fixture": "preallocated static rights on a single disposable PostgreSQL primary",
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=24)
    parser.add_argument("--requests-per-worker", type=int, default=80)
    parser.add_argument("--budget-slots", type=int, default=1536)
    parser.add_argument("--escrow-shards", type=int, default=4)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.workers <= 64 or not 1 <= args.requests_per_worker <= 1000:
        parser.error("Use at most 64 workers and 1,000 requests per worker")
    if not 2 <= args.escrow_shards <= args.workers or not 1 <= args.budget_slots <= 64_000:
        parser.error("Use at least two shards, one worker per shard, and up to 64,000 budget slots")
    if args.budget_slots % args.escrow_shards:
        parser.error("Choose a budget divisible by the number of escrow shards")
    result = benchmark(args.workers, args.requests_per_worker, args.budget_slots, args.escrow_shards)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
