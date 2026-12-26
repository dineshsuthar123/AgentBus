from __future__ import annotations

import asyncio

import httpx
import pytest

from scripts import enterprise_mixed_load as load


@pytest.mark.parametrize(
    ("status", "payload", "classification"),
    (
        (423, {"detail": "Organization subscription is inactive"}, "entitlement_inactive"),
        (429, {"detail": "Plan dispatch limit is exhausted"}, "entitlement_limit"),
        (403, {"detail": "Policy denied this operation"}, "policy_denial"),
        (403, {"detail": "Membership required"}, "authorization_denied"),
        (200, {"jsonrpc": "2.0", "error": {"code": -32000}}, "mcp_rpc_rejected"),
    ),
)
def test_refusal_classes_are_distinct_and_never_count_as_admission(status, payload, classification):
    attempt = load.Attempt()
    with pytest.raises(load.Classification, match=f"^{classification}$"):
        attempt.accept(httpx.Response(status, json=payload))
    assert not attempt.admitted


def test_open_loop_keeps_driver_misses_and_governance_outcomes(monkeypatch, tmp_path):
    monkeypatch.setattr(load, "setup", lambda name, sampler: load.Tenant(name, "fixture", "fixture", "fixture", 1))
    monkeypatch.setattr(load, "connection_resources", lambda sampler: {})
    monkeypatch.setattr(load, "telemetry_entries", lambda _: {})

    async def deny(_http, _tenant, kind, _index, attempt):
        assert kind == "policy_denied"
        attempt.admitted = True
        await asyncio.sleep(0.23)

    monkeypatch.setattr(load, "journey", deny)
    report = asyncio.run(load.run(
        1, 1, 0, None, tmp_path / "progress.json", profile="policy-denied", arrival_rate=8,
    ))
    counts = report["journey_accounting"]
    outcomes = report["outcomes"]
    assert counts["offered"] == sum(outcomes.values()) == 8
    assert outcomes["client_admission_full"] > 0
    assert counts["launched"] == counts["confirmed_admission"] == counts["correctly_completed"]
    assert counts["governance_completions"] == outcomes["expected_policy_denial"]
    assert counts.get("verified_business_writes", 0) == 0
    assert report["successful_journeys_per_second"] == 0
