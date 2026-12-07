"""The standalone invoice verifier rejects inconsistent owned fixture evidence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.enterprise_mediation_evidence import verify, verify_directory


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
    else:
        target["history"][0]["status"] = "voided"
    with pytest.raises(ValueError, match=failure):
        verify(audit, receipt, target, expected)