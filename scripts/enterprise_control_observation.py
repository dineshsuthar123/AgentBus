"""Bounded authorization observations for the owned load fixture."""

from __future__ import annotations

import asyncio
import time


DENIALS = {
    "revoke": (401, "A valid Syndra access token is required"),
    "revoke_preissued": (401, "A valid Syndra access token is required"),
    "cancel": (409, "Action has no current dispatch permit"),
    "lockdown": (423, "Organization action dispatch is locked down"),
}
READ_ONLY_PROBES = {"revoke", "revoke_preissued"}
OBSERVATION_SECONDS = 6
MAX_ATTEMPTS = 6


def _decision(response, expected):
    if response is None or response.status_code in {408, 502, 503, 504}:
        return "transport_uncertain", False
    if response.is_success:
        return "forbidden_success", False
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if (response.status_code, detail) == expected:
        return "expected_denial", False
    if response.status_code == 429:
        # Both recognized refusals occur before the owned /execute handler.
        admission = response.headers.get("X-Syndra-Admission")
        pre_dispatch = detail == "Enterprise ingress is at capacity" or (
            detail == "Enterprise admission limit reached"
            and admission in {"execution", "tenant", "control", "deadline"}
        )
        return "capacity_rejected", pre_dispatch
    return "unexpected_response", False


async def observe_authorization(control, identity, acknowledgement, request):
    expected = DENIALS[control]
    expected_ack = 204 if control in READ_ONLY_PROBES else 200
    status = acknowledgement.get("response_status")
    acknowledged = status == expected_ack
    boundary = {
        "state": "acknowledged" if acknowledged else "transport_uncertain" if status is None else "rejected",
        "expected_status": expected_ack,
        "request": acknowledgement,
    }
    result = {"identity": identity, "acknowledgement": boundary, "authorization": {
        "state": "not_attempted", "expected_status": expected[0], "attempts": [],
        "window_ms": OBSERVATION_SECONDS * 1000, "max_attempts": MAX_ATTEMPTS,
        "elapsed_since_ack_ms": None, "attempt_count": 0,
    }}
    if not acknowledged:
        return result

    authorization = result["authorization"]
    started = time.monotonic()
    deadline = started + OBSERVATION_SECONDS
    for number in range(1, MAX_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        response, recorded = await request(number, min(2, remaining))
        decision, safe_dispatch_retry = _decision(response, expected)
        authorization["attempts"].append({**recorded, "decision": decision,
                                          "explicit_pre_dispatch_refusal": safe_dispatch_retry})
        authorization["state"] = {
            "expected_denial": "denied", "forbidden_success": "failed",
            "transport_uncertain": "inconclusive_transport",
            "capacity_rejected": "inconclusive_capacity",
            "unexpected_response": "inconclusive_unexpected_response",
        }[decision]
        retry = (
            safe_dispatch_retry
            or (control in READ_ONLY_PROBES and decision in {"transport_uncertain", "capacity_rejected"})
        )
        if not retry or number == MAX_ATTEMPTS:
            break
        await asyncio.sleep(min(1, max(0, deadline - time.monotonic())))
    authorization["elapsed_since_ack_ms"] = round((time.monotonic() - started) * 1000, 3)
    authorization["attempt_count"] = len(authorization["attempts"])
    return result
