"""Normalize architecture benchmark results without preserving raw SQL."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from .enterprise_mixed_load import SERVER_REFUSALS


def read_artifact(path: Path) -> str:
    raw = path.read_bytes()
    return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sql_domain(query: str) -> str:
    if re.search(r"\borganizations\b.+\bfor key share\b", query):
        return "shared_authority"
    if re.search(r"\borganizations\b.+\bfor no key update\b", query) or "insert into audit_events" in query:
        return "audit_append"
    if re.search(r"\borganizations\b.+\bfor update\b", query):
        return "exclusive_organization"
    if "budget" in query or "account_gateway_request" in query or "dispatch_meter" in query:
        return "budget_or_quota"
    if "workflow" in query or "runtime_jobs" in query or "job_attempts" in query:
        return "workflow"
    if re.search(r"\b(actions|effect_intents)\b", query):
        return "action_or_effect"
    if re.search(r"\b(agents|principals|credentials)\b", query):
        return "agent_or_identity"
    if "counters" in query:
        return "resource"
    return "other"


def statement_totals(path: Path) -> dict:
    totals: dict[str, Counter] = {}
    for row in csv.DictReader(read_artifact(path).splitlines()):
        domain = sql_domain(" ".join(row["query"].lower().split()))
        current = totals.setdefault(domain, Counter())
        current.update(calls=int(row["calls"]), total_ms=float(row["total_ms"]),
                       shared_blks_hit=int(row["shared_blks_hit"]), shared_blks_read=int(row["shared_blks_read"]))
    return {
        domain: {**counts, "total_ms": round(counts["total_ms"], 3),
                 "mean_ms": round(counts["total_ms"] / counts["calls"], 3)}
        for domain, counts in sorted(totals.items()) if counts["calls"]
    }


def one_report(path: Path) -> dict:
    doc = json.loads(read_artifact(path))
    if doc["complete"] is not True or not doc["service_commit"]:
        raise ValueError(f"Unqualified input report {path.name}")
    wal = path.with_name(path.stem + "-wal.json")
    statement = path.with_name(path.stem + "-statements.csv")
    lock_waits = path.with_name(path.stem + "-lock-waits.json")
    metrics = json.loads(read_artifact(wal)) if wal.exists() else {}
    outcomes = doc["outcomes"]
    segments = doc["segments"]
    samples = doc["samples"]
    counts_by_tenant: dict[str, Counter] = {}
    for segment in segments:
        counts_by_tenant.setdefault(segment["tenant"], Counter()).update(segment["outcomes"])

    def byte_size(value: str) -> float:
        match = re.fullmatch(r"([0-9.]+)(B|kB|MB|GB|KiB|MiB|GiB)", value)
        if match is None:
            raise ValueError(f"Unexpected Docker memory unit in {path.name}")
        number, unit = match.groups()
        order = {"B": 0, "kB": 1, "MB": 2, "GB": 3, "KiB": 1, "MiB": 2, "GiB": 3}[unit]
        return float(number) * (1024 if "i" in unit else 1000) ** order

    cpu = Counter()
    peak_memory = Counter()
    for sample in samples:
        for row in sample["containers"]:
            name = row["Name"].removeprefix("syndra-enterprise-load-")
            cpu[name] = max(cpu[name], float(row["CPUPerc"].rstrip("%")))
            peak_memory[name] = max(peak_memory[name], int(byte_size(row["MemUsage"].split()[0])))
    count_refused = sum(outcomes.get(key, 0) for key in SERVER_REFUSALS)
    driver = sum(count for key, count in outcomes.items() if key.startswith("client_"))
    reported = {
        key: doc[key] for key in ("service_commit", "harness_commit", "service_image", "profile", "clients",
                                  "requested_seconds", "elapsed_seconds", "open_loop_arrivals_per_second",
                                  "successful_journeys_per_second", "outcomes", "success_percentiles_ms",
                                  "refusal_percentiles_ms", "unsuccessful_percentiles_ms", "sampling_errors",
                                  "network_events", "telemetry")
    }
    if "journey_accounting" in doc:
        reported.update({key: doc[key] for key in (
            "measurement", "journey_accounting", "deadline_goodput_per_second", "schedule_delay_percentiles_ms", "segments"
        )})
        reported.update({
            "admission_mode": metrics.get("admission"),
            "peak_ready_jobs": max(sample["ready_jobs"] for sample in samples),
            "peak_oldest_ready_job_ms": max(sample["oldest_ready_job_ms"] for sample in samples),
            "logged_lock_waits": json.loads(read_artifact(lock_waits)) if lock_waits.exists() else None,
        })
    return {
        **reported, "report_sha256": sha256(path), "api_replicas": doc.get("api_replicas", 1),
        "worker_replicas": metrics.get("worker_replicas", 1), "seed_database": metrics.get("seed_database"),
        "wal_bytes": metrics.get("wal_bytes"), "intentional_service_refusals": count_refused,
        "client_driver_misses": driver,
        "other_failures": sum(outcomes.values()) - outcomes.get("ok", 0) - count_refused - driver,
        "database_growth_bytes": samples[-1]["database_bytes"] - samples[0]["database_bytes"],
        "audit_growth": samples[-1]["audit_rows"] - samples[0]["audit_rows"],
        "peak_db_sessions_waiting_for_lock": max(sample["waiting_on_lock"] for sample in samples),
        "peak_cpu_percent": cpu, "peak_memory_bytes": peak_memory, "outcomes_by_tenant": counts_by_tenant,
        "top_statement_totals_by_domain": statement_totals(statement) if statement.exists() else {},
    }


def gather(folder: Path) -> dict:
    result = {}
    for item in sorted(folder.iterdir()):
        if not item.is_dir():
            continue
        marker = item / "exit.txt"
        if not marker.exists():
            continue
        files = sorted(
            path for path in item.glob("*.json")
            if not path.name.endswith(("-wal.json", "-lock-waits.json", ".progress.json"))
            and path.name not in {"hardware.json", "predeclared-plan.json"}
        )
        hardware = item / "hardware.json"
        plan = item / "predeclared-plan.json"
        result[item.name] = {
            **({"predeclared_plan": json.loads(read_artifact(plan)), "status_lines": read_artifact(item / "status.txt").splitlines()}
               if plan.exists() else {}),
            "exit_status": int(read_artifact(marker).strip()),
            "hardware": json.loads(read_artifact(hardware)) if hardware.exists() else {},
            "trials": {path.stem: one_report(path) for path in files},
        }
    return {
        "schema_version": 1,
        "notes": [
            "All scheduled outcomes remain in the report. Open-loop driver misses are separate from service refusals.",
            "Statement totals cover the exported top 24 statements. They include processing and lock wait durations.",
            "WAL position is cluster-wide and can include PostgreSQL background work.",
            "Percent CPU and peak memory are sampled container measurements.",
        ],
        "variants": result,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial_directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = json.dumps(gather(args.trial_directory), indent=2, sort_keys=True) + "\n"
    args.output.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
