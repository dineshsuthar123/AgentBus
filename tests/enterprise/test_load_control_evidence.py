"""Control acknowledgement and authorization decisions use separate evidence."""

import asyncio

import httpx
import pytest

from scripts import enterprise_control_observation as probe


CAPACITY = httpx.Response(429, json={"detail": "Enterprise admission limit reached"},
                          headers={"X-Syndra-Admission": "tenant"})
CANCELLED = httpx.Response(409, json={"detail": "Action has no current dispatch permit"})
REVOKED = httpx.Response(401, json={"detail": "A valid Syndra access token is required"})
IDENTITY = {"action_id": "stable-action", "idempotency_key": "stable-request"}


def exercise(monkeypatch, control, replies, status=200):
    async def skip_delay(seconds):
        assert 0 <= seconds <= 1

    async def request(number, timeout):
        assert 0 < timeout <= 2
        response = next(replies)
        fields = {"response_status": response.status_code} if response else {"transport_error": "ReadTimeout"}
        return response, {"request_id": f"request-{number}", **fields}

    monkeypatch.setattr(probe.asyncio, "sleep", skip_delay)
    acknowledgement = {"request_id": "control", "response_status": status, "response_at": "time"}
    return asyncio.run(probe.observe_authorization(control, IDENTITY, acknowledgement, request))


def test_first_refusal_is_retained_when_dispatch_denial_is_later_observed(monkeypatch):
    report = exercise(monkeypatch, "cancel", iter((CAPACITY, CANCELLED)))
    assert report["acknowledgement"]["state"] == "acknowledged"
    assert report["identity"] == IDENTITY
    authorization = report["authorization"]
    assert authorization["state"] == "denied" and authorization["attempt_count"] == 2
    assert [entry["response_status"] for entry in authorization["attempts"]] == [429, 409]
    assert [entry["request_id"] for entry in authorization["attempts"]] == ["request-1", "request-2"]


def test_persistent_capacity_is_inconclusive_and_bounded(monkeypatch):
    result = exercise(monkeypatch, "lockdown", iter([CAPACITY] * probe.MAX_ATTEMPTS))["authorization"]
    assert result["state"] == "inconclusive_capacity" and result["attempt_count"] == probe.MAX_ATTEMPTS
    assert all(attempt["decision"] == "capacity_rejected" for attempt in result["attempts"])


@pytest.mark.parametrize("uncertain", [None, httpx.Response(502)])
def test_dispatch_transport_uncertainty_is_never_retried(monkeypatch, uncertain):
    result = exercise(monkeypatch, "cancel", iter((uncertain,)))["authorization"]
    assert result["state"] == "inconclusive_transport" and result["attempt_count"] == 1


def test_read_only_probe_can_resolve_transport_uncertainty(monkeypatch):
    result = exercise(monkeypatch, "revoke_preissued", iter((None, REVOKED)), status=204)["authorization"]
    assert result["state"] == "denied"
    assert [entry["decision"] for entry in result["attempts"]] == ["transport_uncertain", "expected_denial"]


@pytest.mark.parametrize(("response", "state"), [
    (httpx.Response(200), "failed"),
    (httpx.Response(429, json={"detail": "Unknown upstream refusal"}), "inconclusive_capacity"),
    (httpx.Response(409, json={"detail": "A different conflict"}), "inconclusive_unexpected_response"),
])
def test_dispatch_stops_on_success_or_an_unrecognized_refusal(monkeypatch, response, state):
    result = exercise(monkeypatch, "cancel", iter((response,)))["authorization"]
    assert result["state"] == state and result["attempt_count"] == 1


def test_unacknowledged_control_never_starts_the_probe(monkeypatch):
    report = exercise(monkeypatch, "lockdown", iter(()), status=None)
    assert report["acknowledgement"]["state"] == "transport_uncertain"
    assert report["authorization"]["state"] == "not_attempted"


def test_degradation_dispatch_probes_require_independent_database_observation(monkeypatch, tmp_path):
    from scripts import enterprise_mixed_load

    monkeypatch.setattr(enterprise_mixed_load, "METRICS_DSN", None)
    with pytest.raises(ValueError, match="independent database read"):
        asyncio.run(enterprise_mixed_load.run(100, 35, .25, 12, tmp_path / "progress.json", profile="degradation"))
