"""Verify a local trial digest and calculate per-offer and lock-chain diagnostics."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from scripts.enterprise_ha_load_summary import _segment, account
from scripts.enterprise_load_diagnostics import category, reconcile_offers
from scripts.enterprise_mixed_load import latency_summary


def distribution(durations):
    histogram = Counter(round(value) for value in durations)
    return {"samples": histogram.total(), "percentiles_ms": latency_summary(histogram) if histogram else None}


def windows(raw):
    """Overlapping event windows are for inspection only. Never sum them."""
    for event in raw["network_events"]:
        if event["event"] == "renewed_credentials":
            end = event["elapsed_seconds"]
            start = end - event.get("duration_ms", 0) / 1_000
        else:
            end = start = event["elapsed_seconds"]
        yield {**event, "from_s": start - 10, "until_s": end + 10}
    for checkpoint in raw.get("timed_checkpoints", {}).get("starts", []):
        at = checkpoint["at_s"]
        yield {"event": "timed_checkpoint_start", "elapsed_seconds": at, "from_s": at - 10, "until_s": at + 10}


def summarize_window(offers, deadline):
    rows = defaultdict(Counter)
    latencies = defaultdict(list)
    delays = []
    for _, tenant, operation, outcome, latency, unresolved, delay in offers:
        label = category(outcome, latency, unresolved, deadline)
        rows[tenant, operation][label] += 1
        latencies["success" if label in {"timely_correct", "late_correct"} else label].append(latency)
        if delay is not None:
            delays.append(delay)
    return {
        "accounting": sum(rows.values(), Counter()),
        "segments": [{"tenant": t, "operation": op, **counts} for (t, op), counts in sorted(rows.items())],
        "latency": {name: distribution(values) for name, values in latencies.items()},
        "driver_delay": distribution(delays),
    }


def claim_metrics(claims):
    results = []
    for claimed in (True, False, None):
        items = [row for row in claims if row["claimed"] is claimed]
        groups = defaultdict(list)
        for row in items:
            for phase, value in row["phases"].items():
                groups[phase].append(value["ms"])
        results.append({
            "claimed": claimed,
            "samples": len(items),
            "phases": {name: {"sum_ms": round(sum(values), 3), **distribution(values)}
                       for name, values in groups.items()},
            "queue_age": distribution(row["queue_age_ms"] for row in items if "queue_age_ms" in row),
        })
    return results


def lock_metrics(samples):
    edges = Counter()
    for sample in samples:
        rows = {row["pid"]: row for row in sample["chain"]}
        for row in rows.values():
            for blocker in row["blockers"]:
                waiting_on = rows.get(blocker, {})
                edges[row["operation"], waiting_on.get("operation"), waiting_on.get("wait_event")] += 1
    return {
        "samples": len(samples),
        "sampler_latency": distribution(row["observed_ms"] for row in samples),
        "peak_active": max((row["active"] for row in samples), default=None),
        "sampled_edges": [
            {"waiter": w, "blocker": b, "blocker_wait": wait, "observations": count}
            for (w, b, wait), count in edges.most_common()
        ],
    }


def correlation(raw):
    """Join only the observed synthetic IDs. Never interpolate absent samples."""
    diagnostics, timing = raw["diagnostics"], raw.get("timing", {})
    steps = diagnostics.get("request_steps")
    if not steps:
        return {"available": False}
    if len(steps) != len(diagnostics["offers"]) or any(len(ids) > 21 for ids in steps):
        raise ValueError("Inconsistent count of journey request steps")
    requests = {request: (i, n) for i, ids in enumerate(steps) for n, request in enumerate(ids)}
    if len(requests) != sum(map(len, steps)):
        raise ValueError("Duplicate request across journeys")
    ingress = timing["ingress_steps"]
    if not requests.keys() >= ingress.keys():
        raise ValueError("Unbound ingress request")
    joins = []
    for index, item in enumerate(timing["sampled_requests"]):
        if item["id"] in requests:
            offer, step = requests[item["id"]]
            joins.append({"offer": offer, "step": step, "api_sample": index, "ingress": item["id"] in ingress})
    groups = defaultdict(list)
    for row in timing["claims"]:
        groups[row["tenant"], row["worker"]].append(row)
    counters = defaultdict(list)
    for window in timing["event_loop_windows"]:
        if window["cpu"]:
            counters[window["replica"]].append(window)
    throttling = []
    for replica, samples in counters.items():
        first, last = samples[0], samples[-1]
        delta = {k: last["cpu"][k] - v for k, v in first["cpu"].items()} if len(samples) > 1 else None
        if delta and min(delta.values()) < 0:
            raise ValueError("Non-monotonic CPU counters")
        throttling.append({"replica": replica, "samples": len(samples), "delta": delta,
                           "elapsed_s": last["epoch_s"] - first["epoch_s"]})
    return {
        "available": True, "requests": len(requests), "ingress": len(ingress), "joins": joins,
        "missing_ingress": len(requests) - len(ingress), "cpu": throttling,
        "workers": [{"tenant": t, "worker": w, "claims": claim_metrics(rows)}
                    for (t, w), rows in sorted(groups.items())],
    }


def investigate(path: Path, digest: str):
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("Raw trial digest mismatch")
    raw = json.loads(payload)
    if raw["complete"] is not True:
        raise ValueError("Incomplete trial")
    counts = account(raw["outcomes"], raw["journey_accounting"], path.name)
    segments = [_segment(item, raw["elapsed_seconds"]) for item in raw["segments"]]
    if (sum((Counter(s["accounting"]) for s in segments), Counter()) != Counter(counts)
            or sum((Counter(s["outcomes"]) for s in segments), Counter()) != Counter(raw["outcomes"])):
        raise ValueError("Segment mismatch")
    result = {
        "schema": 2, "raw_sha256": digest, "application": raw["service_commit"], "harness": raw["harness_commit"],
        "accounting": counts, "outcomes": raw["outcomes"], "segments": segments,
        "drain_seconds": raw["measurement"]["drain_seconds"], "network_events": raw["network_events"],
        "success_ms": raw["success_percentiles_ms"], "refusal_ms": raw["refusal_percentiles_ms"],
        "unsuccessful_ms": raw["unsuccessful_percentiles_ms"], "final_ready": raw["samples"][-1]["ready_jobs"],
        "window_semantics": "Offsets from measurement start, by scheduled offer. Event windows overlap.",
    }
    diagnostics = raw.get("diagnostics", {})
    if not diagnostics.get("enabled"):
        result["temporal_status"] = "unavailable without per-offer timestamps"
        return result
    deadline = raw["measurement"]["journey_deadline_ms"]
    offers = diagnostics["offers"]
    seconds = reconcile_offers(offers, segments, deadline, raw["requested_seconds"], raw["open_loop_arrivals_per_second"])
    result.update(
        temporal_status="reconciled", correlation=correlation(raw),
        seconds=seconds,
        event_windows=[
            {**event, **summarize_window(
                [row for row in offers if event["from_s"] <= row[0] / 1_000_000 < event["until_s"]], deadline,
            )} for event in windows(raw)
        ],
        timed_checkpoints=raw.get("timed_checkpoints"),
        locks=lock_metrics(diagnostics["database_wait_samples"]),
        claims=claim_metrics(raw.get("timing", {}).get("claims", [])),
        claims_truncated=raw.get("timing", {}).get("claims_truncated"),
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = investigate(args.trial, args.sha256)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, sort_keys=True)


if __name__ == "__main__":
    main()
