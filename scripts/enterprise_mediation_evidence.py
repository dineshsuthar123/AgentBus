"""Independently check the pinned invoice fixture's exported audit and target records."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path


def digest(value) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    ).encode("ascii")).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def verify(audit: dict, package: dict, target: dict, expected: dict) -> dict:
    """Check a complete genesis-based fixture export and independently copied target history."""
    tenant = expected["tenant_id"]
    action, blocked = expected["actions"]
    events = audit["events"]
    require(audit["version"] == 1 and audit["tenant_id"] == tenant, "Unexpected audit tenant or version")
    require(audit["after"] == audit["requested_after"] == audit["retired_through"] == 0
            and audit["previous_digest"] == "" and audit["retention_anchor"] is None,
            "The fixture export must cover the genesis range without retirement")
    require(audit["head_sequence"] == len(events), "The export is truncated")
    previous = ""
    keys = ("tenant_id", "sequence", "actor_id", "kind", "target_id", "details", "previous_digest")
    for number, event in enumerate(events, 1):
        body = {key: event[key] for key in keys}
        stamp = datetime.fromisoformat(event["created_at"])
        require(stamp.tzinfo is not None, "Audit event has no UTC offset")
        body["created_at"] = stamp.astimezone(timezone.utc).isoformat()
        require(body["tenant_id"] == tenant and body["sequence"] == number
                and body["previous_digest"] == previous and digest(body) == event["digest"],
                "Audit sequence, tenant, predecessor or digest mismatch")
        previous = event["digest"]
    require(audit["head_digest"] == previous, "The audit head does not match")

    action_events = [event for event in events if event["target_id"] == action["id"]]
    require([item["kind"] for item in action_events] == [
        "action.submitted", "action.approval", "action.approval", "action.dispatch_permitted", "action.completed",
    ], "The declared primary action event inventory is incomplete")
    fingerprint = action["fingerprint"]
    require(action_events[0]["details"]["fingerprint"] == fingerprint, "Submission fingerprint differs")
    require([(item["actor_id"], item["details"]["stage"], item["details"]["decision"], item["details"]["fingerprint"])
             for item in action_events[1:3]] == [
        ("invoice-reviewer", 0, "approve", fingerprint), ("security-reviewer", 1, "approve", fingerprint),
    ], "Exact, separate reviewer decisions were not recorded")
    require(action_events[-1]["details"]["outcome"] == "VERIFIED_SUCCESS", "Audit outcome is not verified")
    require(not any(item["target_id"] == blocked["id"] and item["kind"] == "action.dispatch_permitted" for item in events),
            "The incident-held action obtained dispatch authority")
    lockdown = [item for item in events if item["kind"] == "security.lockdown.updated" and item["target_id"] == tenant]
    revocations = [item for item in events if item["kind"] == "credential.revoked"
                   and item["target_id"] == expected["credential_id"]]
    require(len(lockdown) == len(revocations) == 1 and lockdown[0]["details"]["enabled"] is True
            and action_events[-1]["sequence"] < lockdown[0]["sequence"] < revocations[0]["sequence"]
            and revocations[0]["details"]["agent_id"] == expected["agent_id"],
            "Incident lockdown and workload revocation evidence is missing or out of order")

    receipt = package["receipt"]
    require(package["integrity"] == "content-digest-v1" and digest(receipt) == package["sha256"],
            "Action receipt digest mismatch")
    require((receipt["tenant_id"], receipt["id"], receipt["agent_id"], receipt["fingerprint"], receipt["verification_state"])
            == (tenant, action["id"], expected["agent_id"], fingerprint, "VERIFIED_SUCCESS"),
            "Action receipt scope or verified status mismatch")
    observation = receipt["observation"]
    operation = observation["operation_id"]
    require(observation["connector"] == "owned-billing" and observation["connector_version"] == "1"
            and observation["source"] == "business_http.operation_and_revision"
            and observation["postcondition_matches"] is True and observation["revision"] == 1,
            "Receipt lacks the reviewed connector's independent observation")
    operation_record = {"operation_id": operation, "invoice": "reviewed", "expected_revision": 0,
                        "status": "approved", "result": "applied", "revision": 1}
    revision_record = {"operation_id": operation, "invoice": "reviewed", "status": "approved", "revision": 1}
    require(target["operations"] == [operation_record] and target["history"] == [revision_record],
            "Independent target history differs from the reviewed result")
    require(target["invoices"] == [{"invoice": "after-lockdown", "revision": 0, "status": "draft"},
                                   {"invoice": "reviewed", "revision": 1, "status": "approved"}],
            "Independent invoice state differs from the expected condition")
    require(observation["operation_digest"] == digest(operation_record)
            and observation["revision_digest"] == digest(revision_record), "Target record digests do not match")
    phases = [record["phase"] for record in target["records"] if record["operation_id"] == operation]
    require(phases.count("write_received") == 1 and phases.count("operation_read") >= 2
            and phases.count("revision_read") >= 1 and len(phases) == len(target["records"]),
            "Write or independent observation inventory differs")
    return {
        "tenant_id": tenant, "action_id": action["id"], "operation_id": operation,
        "audit_events": len(events), "audit_head": previous, "receipt_sha256": package["sha256"],
        "target_writes": phases.count("write_received"), "logical_observation_reads": phases.count("operation_read"),
        "target_revision": 1, "content_and_target_consistency": True,
        "signature_checked": False, "witness_checked": False,
    }


def verify_directory(directory: Path) -> dict:
    def load(name: str):
        return json.loads((directory / name).read_bytes())

    return verify(load("studio-audit-export.json"), load("action-receipt.json"),
                  load("target-history.json"), load("expected-review.json"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(verify_directory(args.directory), sort_keys=True, indent=2))


if __name__ == "__main__":
    main()