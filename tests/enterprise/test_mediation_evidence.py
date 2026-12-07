"""The standalone invoice verifier rejects inconsistent owned fixture evidence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.enterprise_mediation_evidence import _signed_review, digest, verify, verify_directory


EVIDENCE = Path(__file__).resolve().parents[2] / "docs/enterprise-readiness/evidence/mediation-journey"


def read(name: str):
    return json.loads((EVIDENCE / name).read_bytes())


def test_invoice_mediation_evidence_matches_the_retained_target_history():
    result = verify_directory(EVIDENCE)
    assert result["content_and_target_consistency"]
    assert result["target_writes"] == 1
    assert result["signature_checked"] is result["witness_checked"] is False


@pytest.mark.parametrize(("mutation", "failure"), [
    ("truncated-audit", "export is truncated"),
    ("changed-receipt", "receipt digest mismatch"),
    ("changed-target", "target history differs"),
    ("changed-arguments", "reviewed invoice arguments"),
])
def test_invoice_mediation_evidence_refuses_an_invalid_inventory(mutation, failure):
    audit = read("studio-audit-export.json")
    receipt = read("action-receipt.json")
    target = read("target-history.json")
    expected = read("expected-review.json")
    if mutation == "truncated-audit":
        audit["events"].pop()
    elif mutation == "changed-receipt":
        receipt["receipt"]["observation"]["revision"] += 1
    elif mutation == "changed-target":
        target["history"][0]["status"] = "voided"
    else:
        expected["arguments"]["expected_revision"] = 2
    with pytest.raises(ValueError, match=failure):
        verify(audit, receipt, target, expected)


def test_signed_review_requires_a_matching_commitment_for_the_observation():
    expected = read("expected-review.json")
    receipt = read("action-receipt.json")["receipt"]
    events = read("studio-audit-export.json")["events"]
    principal = next(event["actor_id"] for event in events if event["kind"] == "action.submitted")
    profile = {
        "principal": principal, "agent_revision": 1,
        "connector": {"tenant": expected["tenant_id"], "name": "owned-billing", "revision": "1",
                      "origin": "http://127.0.0.1:19865", "writer_credential_env": "SYNDRA_MEDIATION_WRITER",
                      "observer_credential_env": "SYNDRA_MEDIATION_OBSERVER"},
    }
    completion = next(event for event in events if event["kind"] == "action.completed")
    with pytest.raises(ValueError, match="does not bind the receipt observation"):
        _signed_review(expected, receipt, profile, events)
    completion["details"]["observation_digest"] = digest(receipt["observation"])
    _signed_review(expected, receipt, profile, events)
    receipt["observation"]["operation_id"] = "different-operation"
    with pytest.raises(ValueError, match="does not bind the receipt observation"):
        _signed_review(expected, receipt, profile, events)