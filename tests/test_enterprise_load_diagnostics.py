from __future__ import annotations

import json
from copy import deepcopy

import pytest

from scripts.enterprise_ha_load import summarise_timings
from scripts.enterprise_load_diagnostics import (
    category,
    checkpoint_starts,
    reconcile_offers,
)


def test_counts_and_durations_in_distinct_units():
    item = {
        "lane": "execution", "id": "0" * 32, "status": 429, "admission_ms": 3.1,
        "occupancy_on_admission": {"execution": 6}, "phases": {},
    }
    result = summarise_timings("", "syndra-load " + json.dumps(item), {})
    assert result["schema_version"] == 2
    duration, occupancy = result["segments"]
    assert duration["percentiles_ms"]["p99"] == 3 and "percentiles_count" not in duration
    assert occupancy["percentiles_count"]["p99"] == 6 and "percentiles_ms" not in occupancy
    assert occupancy["outcome"] == "refused"


def test_checkpoint_receipts_strictly_inside_measurement_only():
    log = "\n".join([
        f"pg1 | 1970-01-01T00:00:0{i}.000000000Z LOG: checkpoint starting: time" for i in range(5)
    ] + ["1970-01-01T00:00:02Z checkpoint starting: immediate"])
    result = checkpoint_starts(log, {"start_epoch_s": 1, "end_epoch_s": 4})
    assert result["inside"] == 2
    assert [r["at_s"] for r in result["starts"]] == [-1, 0, 1, 2, 3]


def test_per_offer_exclusive_accounting_detects_missing_duplicate_and_changed_records():
    values = [
        ("ok", 4630, False), ("ok", 4631, False), ("tenant_admission", 9, False),
        ("client_schedule_late", 0, False), ("http_503", 40, False), ("journey_timeout", 25000, True),
    ]
    totals = [category(*item, 4630) for item in values]
    assert totals == [
        "timely_correct", "late_correct", "explicit_refusal", "driver_miss", "other_failure", "unresolved_effect",
    ]
    segments = [{
        "tenant": "a", "operation": "counter_approve_and_verify",
        "accounting": {"offered": 6, **dict.fromkeys(totals, 1)},
        "outcomes": {"ok": 2, **dict.fromkeys([value[0] for value in values[2:]], 1)},
    }]
    offers = [[index * 500_000, "a", "counter_approve_and_verify", *item, 0] for index, item in enumerate(values)]
    seconds = reconcile_offers(offers[::-1], segments, 4630, 3, 2)
    assert seconds[0] == {"second": 0, "timely_correct": 1, "late_correct": 1}
    changed = deepcopy(offers)
    changed[0][4] += 1
    for bad in (changed, offers[1:], offers[1:] + [offers[-1]]):
        with pytest.raises(ValueError):
            reconcile_offers(bad, segments, 4630, 3, 2)


def test_calibration_is_separate_and_balanced():
    from scripts.enterprise_observer_calibration import protocol
    from scripts.qualification_enterprise import plan

    comparison = protocol()
    assert comparison["experiment"] == "observer-calibration-v1"
    assert [item["observer"] for item in comparison["trials"]] == [False, True, True, False]
    assert {item["rate"] for item in comparison["trials"]} == {25}
    assert "experiment" not in plan("sustained")


def test_renewal_requires_original_identity_and_new_agent_credential(monkeypatch):
    import httpx

    from scripts import enterprise_mixed_load as driver

    tenant = driver.Tenant("lab", "owner", "workload", "first", 1)
    client = httpx.Client
    issued = {"token": "fresh"}
    identity = {"agent_id": "workload"}

    def respond(request):
        if request.method == "POST":
            assert request.url.path == "/v1/agents/workload/credentials"
            assert request.headers["authorization"] == "Bearer owner"
            assert json.loads(request.content) == {"ttl_seconds": 3600}
            return httpx.Response(201, json=issued)
        assert request.url.path == "/v1/me"
        assert request.headers["authorization"] == "Bearer " + issued["token"]
        return httpx.Response(200, json=identity)

    monkeypatch.setattr(driver.httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    assert driver.renew_agent(tenant) == driver.Tenant("lab", "owner", "workload", "fresh", 1)
    issued["token"] = tenant.agent_token
    with pytest.raises(ValueError, match="identity"):
        driver.renew_agent(tenant)
    issued["token"] = "fresh"
    identity["agent_id"] = "other"
    with pytest.raises(ValueError, match="identity"):
        driver.renew_agent(tenant)


def test_forensics_refuses_unbound_reports_and_keeps_latency_classes_separate(tmp_path):
    from scripts.enterprise_load_forensics import investigate, summarize_window

    file = tmp_path / "trial.json"
    file.write_bytes(b"{}")
    with pytest.raises(ValueError, match="digest"):
        investigate(file, "f" * 64)
    result = summarize_window([
        [0, "t", "operation", "tenant_admission", 1, False, 0],
        [1, "t", "operation", "ok", 6000, False, 0],
        [2, "t", "operation", "http_503", 16, False, 0],
    ], 4630)
    assert result["latency"]["success"]["percentiles_ms"]["p99"] == 6000
    assert result["latency"]["explicit_refusal"]["percentiles_ms"]["p99"] == 1
    assert result["latency"]["other_failure"]["percentiles_ms"]["p99"] == 16


def test_request_correlations_are_bounded_and_do_not_mix_replica_counters():
    from scripts.enterprise_load_forensics import correlation

    ids = ["a" * 32, "b" * 32]
    ingress = json.dumps({
        "id": ids[0], "lane": "0", "status": 429, "total_seconds": "0.012",
        "connect_seconds": "-", "header_seconds": "-", "upstream_seconds": "-",
    })
    item = {"lane": "execution", "id": ids[1], "status": 503, "phases": {}, "replica": "second"}
    steps = [ids, []]
    timing = summarise_timings(ingress, "syndra-load " + json.dumps(item), {}, steps)
    assert timing["ingress_steps"] == {ids[0]: {"status": 429, "total_ms": 12}}
    timing["claims"] = [{"worker": "w1", "tenant": "t1", "claimed": False, "phases": {}}]
    timing["event_loop_windows"] = [
        {"epoch_s": 1, "replica": "first", "cpu": {"nr_throttled": 88}},
        {"epoch_s": 2, "replica": "second", "cpu": {"nr_throttled": 2}},
        {"epoch_s": 3, "replica": "first", "cpu": {"nr_throttled": 94}},
    ]
    raw = {"timing": timing, "diagnostics": {"request_steps": steps, "offers": [[], []]}}
    result = correlation(raw)
    assert result["joins"] == [{"offer": 0, "step": 1, "api_sample": 0, "ingress": False}]
    assert result["missing_ingress"] == 1
    assert [r["delta"] for r in result["cpu"]] == [{"nr_throttled": 6}, None]
    assert result["workers"][0]["claims"][1]["samples"] == 1
    for invalid in ([[ids[0]], [ids[0]]], [ids], [ids * 11, []]):
        raw["diagnostics"]["request_steps"] = invalid
        with pytest.raises(ValueError):
            correlation(raw)
    with pytest.raises(ValueError):
        summarise_timings(ingress, "", {}, [["sensitive-label"]])
    with pytest.raises(ValueError):
        summarise_timings(ingress + "\n" + ingress, "", {}, steps)


def test_claim_timing_only_identifies_fixture_tenants(monkeypatch):
    from agentbus.enterprise import telemetry

    monkeypatch.setattr(telemetry, "_request_timings", True)
    with telemetry.load_claim_timing("benchmark-alpha") as sample:
        assert sample["tenant"] == "t1"
    with telemetry.load_claim_timing("customer-private") as sample:
        assert sample["tenant"] == "other" and "customer-private" not in json.dumps(sample)
