import hashlib
import json

import pytest

from scripts.enterprise_ha_load_summary import account, markdown, summarise


def _file(folder, name, payload):
    data = json.dumps(payload).encode("utf-8")
    (folder / name).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _attempt(folder):
    base = {"mode": "fixed", "seconds": 20, "rate": 1, "delay_ms": 0, "stream_ms": 0, "interrupt_at": None}
    objectives = {"healthy_timely_fraction": 0.99, "closed_successful_rate": 37.3,
               "closed_success_p99_ms": 4630, "journey_deadline_ms": 4630}
    trials = [{**base, "name": "fixed-open"}, {**base, "name": "adaptive-closed", "mode": "adaptive", "rate": None}]
    _file(folder, "plan.json", {"version": 1, "application_durability": "remote_apply", "warmup_seconds": 8,
                               "clients": 100, "replicas": {"api": 2, "worker": 2}, "engineering_objectives": objectives,
                               "trials": trials})
    _file(folder, "profile.json", {"application": "app", "source": "harness", "images": {"api": {"id": "oci"}}})
    read_outcomes = {"ok": 10, "tenant_admission": 2, "client_schedule_late": 1}
    write_outcomes = {"ok": 4, "transport_ReadTimeout": 2, "client_admission_full": 1}
    read_counts = {"offered": 13, "scheduled": 12, "launched": 12, "confirmed_admission": 10,
                   "correctly_completed": 10, "completed_within_deadline": 9, "completed_within_window": 10}
    write_counts = {"offered": 7, "scheduled": 7, "launched": 6, "confirmed_admission": 6,
                    "correctly_completed": 4, "completed_within_deadline": 3, "completed_within_window": 3,
                    "unresolved_write_at_driver_end": 1}
    combined = {key: read_counts.get(key, 0) + write_counts.get(key, 0) for key in read_counts.keys() | write_counts.keys()}

    def latencies(success, refusal, p99):
        return {"success_latency_samples": success, "refusal_latency_samples": refusal,
                "success_percentiles_ms": {"p50": 100, "p95": 200, "p99": p99, "p99_9": 7000},
                "refusal_percentiles_ms": {"p50": 100, "p95": 100, "p99": 100, "p99_9": 100}}

    output = []
    for trial, p99 in zip(trials, (5500, 6200), strict=True):
        output.append({
            "config": trial, "complete": True, "service_commit": "app", "harness_commit": "harness",
            "service_image": "oci", "api_replicas": 2, "clients": 100, "requested_seconds": 20,
            "open_loop_arrivals_per_second": trial["rate"], "elapsed_seconds": 20.5,
            "measurement": {"warmup_seconds": 8, "journey_deadline_ms": 4630, "drain_seconds": 0.5},
            "outcomes": {**read_outcomes, **write_outcomes, "ok": 14},
            "journey_accounting": combined, **latencies(14, 2, p99),
            "segments": [
                {"tenant": "benchmark-alpha", "operation": "mcp:load-east", "outcomes": read_outcomes,
                 "journey_accounting": read_counts, "schedule_delay_percentiles_ms": {}, **latencies(10, 2, p99)},
                {"tenant": "benchmark-gamma", "operation": "counter_approve_and_verify", "outcomes": write_outcomes,
                 "journey_accounting": write_counts, "schedule_delay_percentiles_ms": {}, **latencies(4, 0, p99)},
            ],
            "samples": [
                {"database_bytes": 400, "wal_position_bytes": 700, "ready_jobs": 0,
                 "checkpointer": {"num_timed": 4, "stats_reset": "same"}},
                {"database_bytes": 490, "wal_position_bytes": 820, "ready_jobs": 4,
                 "checkpointer": {"num_timed": 7, "stats_reset": "same"}},
            ],
            "primary": "pg1", "synchronous_standby": "pg2", "timing": {}, "client_header_latency": {},
            "schedule_delay_percentiles_ms": {}, "control_timings": {}, "network_events": [],
            "lock_waits": {}, "telemetry": {}, "sampling_errors": [],
        })
    return trials, output


def test_report_partitions_offers_and_retains_distinct_latency_samples(tmp_path):
    trials, payloads = _attempt(tmp_path)
    status = {trial["name"]: {"status": "observed",
                             "report_sha256": _file(tmp_path, trial["name"] + ".json", payload)}
              for trial, payload in zip(trials, payloads, strict=True)}
    _file(tmp_path, "status.json", status)
    report = summarise(tmp_path)
    assert report["complete"]
    first, second = report["trials"]
    assert first["accounting"] == {"offered": 20, "timely_correct": 12, "late_correct": 2,
                                   "explicit_refusal": 2, "other_failure": 1, "driver_miss": 2,
                                   "unresolved_effect": 1}
    assert first["resources"]["database_bytes"]["growth"] == 90
    assert first["resources"]["wal_position_bytes"]["growth"] == 120
    assert first["resources"]["checkpointer"]["delta"] == {"num_timed": 3}
    assert first["segments"][1]["refusal_latency"] == {"samples": 0, "percentiles_ms": None}
    assert first["success_latency"]["percentiles_ms"]["p99"] == 5500
    assert second["success_latency"]["percentiles_ms"]["p99"] == 6200
    assert "5500" in markdown(report) and "6200" in markdown(report)


def test_failed_attempt_preserves_progress_without_qualified_metrics(tmp_path):
    _attempt(tmp_path)
    _file(tmp_path, "status.json", {"fixed-open": {"status": "failed", "error_type": "RuntimeError"}})
    _file(tmp_path, "fixed-open.progress.json", {"observed_seconds": 4, "outcomes": {"ok": 2}})
    report = summarise(tmp_path)
    assert not report["complete"]
    failed, unstarted = report["trials"]
    assert failed["unfinished_progress"] == {"observed_seconds": 4, "outcomes": {"ok": 2}}
    assert "successful_journeys_per_second" not in failed
    assert unstarted["status"] == {"status": "not_started"}


def test_refuses_status_out_of_plan_order_and_wrong_report_digest(tmp_path):
    trials, payloads = _attempt(tmp_path)
    _file(tmp_path, "status.json", {"adaptive-closed": {"status": "running"}})
    with pytest.raises(ValueError, match="status trial inventory"):
        summarise(tmp_path)
    _file(tmp_path, trials[0]["name"] + ".json", payloads[0])
    _file(tmp_path, "status.json", {"fixed-open": {"status": "observed", "report_sha256": "wrong"}})
    with pytest.raises(ValueError, match="report digest"):
        summarise(tmp_path)


def test_unresolved_does_not_allow_double_counting_a_refusal():
    with pytest.raises(ValueError, match="inconsistent"):
        account({"execution_admission": 1}, {"offered": 1, "scheduled": 1, "launched": 1,
                                            "unresolved_write_at_driver_end": 1}, "synthetic")
