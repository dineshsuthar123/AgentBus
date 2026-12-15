"""Validate a Patroni load campaign and summarize each trial without pooling latencies."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

# Keep this outcome classification aligned with enterprise_mixed_load's sampled refusals.
REFUSALS = frozenset({
    "ingress_backpressure", "queue_backpressure", "connector_quota", "gateway_backpressure",
    "policy_quota", "rate_limited", "execution_admission", "tenant_admission", "control_admission",
    "deadline_admission",
})
DRIVER_MISSES = frozenset({"client_schedule_late", "client_admission_full"})
UINT = ("offered", "scheduled", "launched", "confirmed_admission", "correctly_completed",
        "completed_within_deadline", "completed_within_window", "unresolved_write_at_driver_end")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field {key}")
        result[key] = value
    return result


def _read(path):
    value = json.loads(path.read_bytes(), object_pairs_hook=_unique_object)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _count_map(value, label):
    if not isinstance(value, dict) or any(type(n) is not int or n < 0 for n in value.values()):
        raise ValueError(f"{label} has invalid counts")
    return Counter(value)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def account(outcomes, pipeline, label):
    """Assign each offered operation to a single terminal category."""
    counts = _count_map(outcomes, f"{label} outcomes")
    phases = _count_map(pipeline, f"{label} pipeline")
    offered, scheduled, launched, admitted, correct, timely, inside_window, unresolved = (
        phases[key] for key in UINT
    )
    refused = sum(counts[key] for key in REFUSALS)
    misses = sum(counts[key] for key in DRIVER_MISSES)
    other = offered - correct - refused - misses - unresolved
    if (offered != counts.total() or offered - launched != misses
            or not 0 <= admitted <= launched <= scheduled <= offered
            or not 0 <= timely <= correct <= admitted or not 0 <= inside_window <= correct
            or correct != counts["ok"] + counts["expected_policy_denial"] or other < 0):
        raise ValueError(f"{label} has inconsistent offered-operation accounting")
    return {
        "offered": offered, "timely_correct": timely, "late_correct": correct - timely,
        "explicit_refusal": refused, "other_failure": other, "driver_miss": misses,
        "unresolved_effect": unresolved,
    }


def _elapsed(report):
    elapsed = report["elapsed_seconds"]
    if not _number(elapsed) or elapsed <= 0:
        raise ValueError("Invalid measurement duration")
    return elapsed


def _latency(report, prefix, samples):
    raw = report[f"{prefix}_percentiles_ms"]
    if report[f"{prefix}_latency_samples"] != samples:
        raise ValueError(f"Invalid {prefix} latency sample count")
    if not isinstance(raw, dict) or any(not _number(raw.get(key)) or raw[key] < 0
                                       for key in ("p50", "p95", "p99", "p99_9")):
        raise ValueError(f"Invalid {prefix} latency summary")
    return {"samples": samples, "percentiles_ms": raw if samples else None}


def _segment(segment, elapsed):
    label = f"{segment['tenant']}/{segment['operation']}"
    totals = account(segment["outcomes"], segment["journey_accounting"], label)
    if totals["unresolved_effect"] and segment["operation"] != "counter_approve_and_verify":
        raise ValueError(f"{label} reports an unresolved write for a read-only operation")
    return {
        "tenant": segment["tenant"], "operation": segment["operation"], "accounting": totals,
        "outcomes": segment["outcomes"], "journey_accounting": segment["journey_accounting"],
        "successful_journeys_per_second": round(segment["outcomes"].get("ok", 0) / elapsed, 3),
        "success_latency": _latency(segment, "success", totals["timely_correct"] + totals["late_correct"]),
        "refusal_latency": _latency(segment, "refusal", totals["explicit_refusal"]),
        "schedule_delay_percentiles_ms": segment["schedule_delay_percentiles_ms"],
    }


def _counter_delta(start, end):
    if not isinstance(start, dict) or not isinstance(end, dict) or start.get("stats_reset") != end.get("stats_reset"):
        return None
    result = {key: value - start[key] for key, value in end.items()
              if key in start and _number(start[key]) and _number(value)}
    return result if all(value >= 0 for value in result.values()) else None


def _resources(samples):
    if len(samples) < 2:
        raise ValueError("Observed trial requires initial and final resource samples")
    first, last = samples[0], samples[-1]
    metrics = {
        key: {phase: sample.get(key) for phase, sample in (("initial", first), ("final", last))}
        for key in ("database_bytes", "wal_position_bytes", "audit_rows")
    }
    for values in metrics.values():
        if all(_number(value) for value in values.values()):
            values["growth"] = values["final"] - values["initial"]
    return {
        "window": "Resource deltas include warmup, measurement, drain, and the bounded control probes.",
        "samples": len(samples), **metrics,
        "checkpointer": {"initial": first.get("checkpointer"), "final": last.get("checkpointer"),
                         "delta": _counter_delta(first.get("checkpointer"), last.get("checkpointer"))},
        "wal_counters": {"initial": first.get("wal"), "final": last.get("wal"),
                         "delta": _counter_delta(first.get("wal"), last.get("wal"))},
        "peak": {key: max((s[key] for s in samples if _number(s.get(key))), default=None)
                 for key in ("active", "sessions", "waiting_on_lock", "sync_waiters", "ready_jobs",
                             "oldest_ready_job_ms")},
        "final_ready_jobs": last.get("ready_jobs"),
    }


def _observed(raw, trial, plan, profile):
    measurement = raw["measurement"]
    objectives = plan["engineering_objectives"]
    actual = (raw["service_commit"], raw["harness_commit"], raw["service_image"], raw["api_replicas"],
              raw["clients"], raw["requested_seconds"], raw["open_loop_arrivals_per_second"],
              measurement["warmup_seconds"], measurement["journey_deadline_ms"])
    expected = (profile["application"], profile["source"], profile["images"]["api"]["id"], plan["replicas"]["api"],
                plan["clients"], trial["seconds"], trial["rate"], plan["warmup_seconds"],
                objectives["journey_deadline_ms"])
    if raw["complete"] is not True or raw["config"] != trial or actual != expected:
        raise ValueError(f"{trial['name']} report differs from its frozen plan/profile")
    elapsed = _elapsed(raw)
    totals = account(raw["outcomes"], raw["journey_accounting"], trial["name"])
    if trial["rate"] is not None and totals["offered"] != trial["rate"] * trial["seconds"]:
        raise ValueError(f"{trial['name']} does not account for every planned open-loop arrival")
    segments = [_segment(item, elapsed) for item in raw["segments"]]
    unique_segments = {(item["tenant"], item["operation"]) for item in segments}
    if (len(unique_segments) != len(segments)
            or sum((Counter(item["outcomes"]) for item in segments), Counter()) != Counter(raw["outcomes"])
            or sum((Counter(item["journey_accounting"]) for item in segments), Counter())
            != Counter(raw["journey_accounting"])):
        raise ValueError(f"{trial['name']} segments do not reconcile with the report")
    diagnostics = raw.get("diagnostics", {})
    timeline = None
    if diagnostics.get("enabled"):
        from scripts.enterprise_load_diagnostics import reconcile_offers
        timeline = reconcile_offers(diagnostics["offers"], segments, measurement["journey_deadline_ms"],
                                    trial["seconds"], trial["rate"])
    success = _latency(raw, "success", totals["timely_correct"] + totals["late_correct"])
    refusal = _latency(raw, "refusal", totals["explicit_refusal"])
    successful_rate = raw["outcomes"].get("ok", 0) / elapsed
    timely_fraction = totals["timely_correct"] / totals["offered"] if totals["offered"] else 0
    qualification = None
    if trial["rate"] is None:
        qualification = (successful_rate >= objectives["closed_successful_rate"]
                         and success["percentiles_ms"] is not None
                         and success["percentiles_ms"]["p99"] <= objectives["closed_success_p99_ms"])
    elif not (trial["delay_ms"] or trial["stream_ms"] or trial["interrupt_at"] is not None):
        qualification = timely_fraction >= objectives["healthy_timely_fraction"]
    closed_threshold = trial["rate"] is None
    return {
        "accounting": totals, "outcomes": raw["outcomes"], "journey_accounting": raw["journey_accounting"],
        "successful_journeys_per_second": round(successful_rate, 3), "timely_fraction": round(timely_fraction, 5),
        "timely_correct_per_planned_second": round(totals["timely_correct"] / trial["seconds"], 3),
        "success_latency": success, "refusal_latency": refusal,
        "measurement": {**measurement, "elapsed_seconds_with_drain": elapsed},
        "engineering_objective": {
            "name": ("closed_rate_and_p99" if closed_threshold else "healthy_open_timely_fraction")
            if qualification is not None else None,
            "met": qualification,
        },
        "segments": segments,
        "timing": raw["timing"], "client_header_latency": raw["client_header_latency"],
        "schedule_delay_percentiles_ms": raw["schedule_delay_percentiles_ms"],
        "control_timings": raw["control_timings"], "control_observations": raw.get("control_observations", {}),
        "network_events": raw["network_events"],
        "offer_seconds": timeline, "timed_checkpoints": raw.get("timed_checkpoints"),
        "resources": _resources(raw["samples"]), "lock_waits": raw["lock_waits"],
        "telemetry": raw["telemetry"], "sampling_errors": raw["sampling_errors"],
        "primary": raw["primary"], "synchronous_standby": raw["synchronous_standby"],
    }


def summarise(folder):
    plan = _read(folder / "plan.json")
    status_file, profile_file = folder / "status.json", folder / "profile.json"
    status = _read(status_file) if status_file.is_file() else {}
    profile = _read(profile_file) if profile_file.is_file() else None
    trials = plan["trials"]
    names = [trial["name"] for trial in trials]
    if (plan["version"] != 1 or plan["application_durability"] != "remote_apply"
            or plan["replicas"] != {"api": 2, "worker": 2} or not 1 <= len(names) <= 20
            or len(set(names)) != len(names) or any(not re.fullmatch(r"[a-z][a-z0-9-]{0,35}", n) for n in names)
            or set(status) != set(names[:len(status)])):
        raise ValueError("Invalid synchronous plan or status trial inventory")
    results = []
    for index, trial in enumerate(trials):
        name = trial["name"]
        state = status.get(name, {"status": "not_started"})
        kind = state["status"]
        if (name in status and kind not in {"running", "failed", "observed"}
                or kind in {"running", "failed"} and index != len(status) - 1):
            raise ValueError(f"{name} has invalid attempt status")
        record = {"trial": trial, "status": state}
        if kind == "observed":
            if profile is None:
                raise ValueError("Observed trials require their recorded deployment profile")
            report = folder / (name + ".json")
            if hashlib.sha256(report.read_bytes()).hexdigest() != state.get("report_sha256"):
                raise ValueError(f"{name} report digest differs from its completion status")
            record.update(_observed(_read(report), trial, plan, profile))
        else:
            progress = folder / (name + ".progress.json")
            if progress.is_file():
                snapshot = _read(progress)
                record["unfinished_progress"] = {key: snapshot[key] for key in (
                    "observed_seconds", "journey_accounting", "outcomes", "sampling_errors", "network_events"
                ) if key in snapshot}
        results.append(record)
    return {
        "schema_version": 1, "complete": sum(item["status"]["status"] == "observed" for item in results) == len(names),
        "plan": plan, "profile": profile, "trials": results,
        "accounting_scope": "Refusals follow the driver's sampled backpressure and limit outcomes. "
                            "Unresolved effects are exclusive of other failures. Raw outcomes remain available.",
        "dependency_assignments": {
            "open_loop_degradation": {"benchmark-alpha": "east", "benchmark-beta": "mixed, shares east",
                                      "benchmark-gamma": "independent of east"},
            "closed_loop": "The mixed workload uses both peers.",
        },
    }


def markdown(report):
    def latency(row, kind):
        values = row[f"{kind}_latency"]["percentiles_ms"]
        return str(values["p99"]) if values else "?"

    lines = [
        "# Synchronous HA load qualification",
        "",
        "| Trial | Status | Offered | Timely | Late | Refused | Other | Driver misses | Unresolved | Success/s | Success p99 ms | Refusal p99 ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    totals = ("offered", "timely_correct", "late_correct", "explicit_refusal", "other_failure", "driver_miss",
              "unresolved_effect")
    for row in report["trials"]:
        name, state = row["trial"]["name"], row["status"]["status"]
        cells = [name, state]
        if state == "observed":
            cells.extend(str(row["accounting"][key]) for key in totals)
            cells.extend([f"{row['successful_journeys_per_second']:.3f}", latency(row, "success"), latency(row, "refusal")])
        else:
            cells.extend(["?"] * 10)
        lines.append("| " + " | ".join(cells) + " |")
    observed = [row for row in report["trials"] if row["status"]["status"] == "observed"]
    if observed:
        lines.extend([
            "",
            "| Trial | Drain s | Database growth bytes | WAL growth bytes | Checkpoints timed / requested | Peak ready jobs |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for row in observed:
            resources = row["resources"]
            changes = resources["checkpointer"]["delta"] or {}
            checkpoints = f'{changes.get("num_timed", "?")} / {changes.get("num_requested", "?")}'
            values = (row["trial"]["name"], row["measurement"]["drain_seconds"],
                      resources["database_bytes"].get("growth", "?"), resources["wal_position_bytes"].get("growth", "?"),
                      checkpoints, resources["peak"]["ready_jobs"])
            lines.append("| " + " | ".join("?" if value is None else str(value) for value in values) + " |")
    lines.extend(["", "Each p99 belongs to one trial. The JSON records sample counts, measurement boundaries, "
                       "connection and ingress timings, and bounded control requests."])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--json-output", type=Path)
    parser.add_argument("--markdown-output", type=Path)
    parser.add_argument("--require-complete", action="store_true", help="Return status 1 for an incomplete campaign.")
    args = parser.parse_args()
    try:
        report = summarise(args.folder)
        input_names = {"plan.json", "profile.json", "status.json"}
        for trial in report["plan"]["trials"]:
            input_names.update((f'{trial["name"]}.json', f'{trial["name"]}.progress.json'))
        inputs = {(args.folder / item).resolve() for item in input_names}
        outputs = [path.resolve() for path in (args.json_output, args.markdown_output) if path]
        if len(outputs) != len(set(outputs)) or inputs.intersection(outputs):
            raise ValueError("Choose distinct output paths outside the campaign input files")
        formatted = markdown(report)
        if args.json_output:
            args.json_output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if args.markdown_output:
            args.markdown_output.write_text(formatted, encoding="utf-8")
        else:
            print(formatted, end="")
        return int(args.require_complete and not report["complete"])
    except (KeyError, ValueError, TypeError, OSError) as exc:
        parser.exit(2, f"Invalid campaign output: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
