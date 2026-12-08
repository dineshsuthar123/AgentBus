"""Independently check the pinned invoice fixture's exported audit and target records."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path


EVIDENCE_FILES = (
    "expected-review.json", "review-profile.json", "review.json", "lockdown.json", "export.json",
    "studio-audit-export.json", "action-receipt.json", "target-history.json", "target-restart.json",
    "dispatch-checkpoint.json", "final-checkpoint.json", "inventory.json", "result.json",
    "trust/registry.json", "trust/witness-ca.pem",
)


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
    require(expected["arguments"] == {"expected_revision": 0, "status": "approved"},
            "The reviewed invoice arguments differ from the declared target outcome")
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


def _signed_review(expected: dict, receipt: dict, profile: dict, events: list[dict]) -> None:
    actions = expected["actions"]
    connector = {**profile["connector"], "contract": "http.business.invoice.set_status", "version": 1}
    require(connector["tenant"] == expected["tenant_id"] and connector["name"] == "owned-billing"
            and connector["revision"] == "1", "The fixture connector profile does not match the receipt")
    for action in actions:
        related = [event for event in events if event["target_id"] == action["id"]]
        submission, = (event for event in related if event["kind"] == "action.submitted")
        policy_version = submission["details"]["policy_version"]
        request = {"agent_id": expected["agent_id"], "operation": connector["contract"],
                   "resource": action["resource"], "arguments": expected["arguments"]}
        fingerprint = digest({"version": 1, "request": digest(request), "principal": profile["principal"],
                              "agent_revision": profile["agent_revision"], "policy_version": policy_version,
                              "effect_connector_digest": digest(connector)})
        require(fingerprint == action["fingerprint"] == submission["details"]["fingerprint"]
                and submission["actor_id"] == profile["principal"], "The signed fingerprint does not bind the review inputs")
        approvals = [event for event in related if event["kind"] == "action.approval"]
        require([(event["actor_id"], event["details"]["stage"], event["details"]["decision"],
                  event["details"]["fingerprint"]) for event in approvals] == [
            ("invoice-reviewer", 0, "approve", fingerprint), ("security-reviewer", 1, "approve", fingerprint),
        ], "The signed checkpoints do not contain the exact separate approvals")
    completion, = (event for event in events if event["target_id"] == actions[0]["id"]
                   and event["kind"] == "action.completed")
    details = completion["details"]
    require(details.get("report_digest") == receipt["reported_result"]["digest"]
            and details.get("observation_digest") == digest(receipt["observation"]),
            "The signed completion does not bind the receipt observation")


def verify_signed_directory(
    directory: Path, *, pinned_digest: str, registry_path: Path, checkpoint_path: Path,
    archive_path: Path | None = None, witness_origin: str | None = None, witness_ca: Path | None = None,
) -> dict:
    from agentbus.enterprise.audit_archive import LocalAuditArchive, canonical_json
    from agentbus.enterprise.audit_merkle import AuditTreeReceipt
    from agentbus.enterprise.audit_witness import load_witness_registry
    from agentbus.enterprise.audit_witness_remote import READ_TOKEN_ENV, RemoteWitness
    from scripts.enterprise_verify_audit_inventory import (
        MAX_CHECKPOINT_BYTES, MAX_INVENTORY_BYTES, _bounded_read, verify_inventory,
    )

    require((witness_origin is None) == (witness_ca is None), "Live witness verification requires both origin and TLS CA")
    result = verify_directory(directory)
    expected = json.loads((directory / "expected-review.json").read_bytes())
    receipt = json.loads((directory / "action-receipt.json").read_bytes())["receipt"]
    target = json.loads((directory / "target-history.json").read_bytes())
    profile = json.loads((directory / "review-profile.json").read_bytes())
    restart = json.loads((directory / "target-restart.json").read_bytes())
    before, after = restart["before_snapshot"], restart["after_snapshot"]
    require(restart["before_container_id"] != restart["after_container_id"] and before == after
            and all(after[key] == target[key] for key in ("invoices", "operations", "history"))
            and target["records"][:len(after["records"])] == after["records"]
            and after["operations"] and after["records"],
            "The recreated target does not retain the pre-recovery operation history")

    inventory_raw = _bounded_read(directory / "inventory.json", MAX_INVENTORY_BYTES)
    checkpoint = AuditTreeReceipt.model_validate_json(_bounded_read(checkpoint_path, MAX_CHECKPOINT_BYTES))
    registry = load_witness_registry(registry_path)
    archive = LocalAuditArchive(archive_path if archive_path is not None else directory / "archive")
    final = verify_inventory(inventory_raw, pinned_digest=pinned_digest, checkpoint=checkpoint,
                             registry=registry, archive=archive)
    inventory = json.loads(inventory_raw)
    segments = inventory["segments"]
    dispatch_checkpoint = AuditTreeReceipt.model_validate_json(
        _bounded_read(directory / "dispatch-checkpoint.json", MAX_CHECKPOINT_BYTES),
    )
    require(len(segments) == 2 and segments[0]["last_sequence"] == dispatch_checkpoint.tree_size
            and dispatch_checkpoint.tree_size < checkpoint.tree_size,
            "The inventory must cover the distinct live dispatch and completed prefixes")
    first_raw = canonical_json({**inventory, "segments": segments[:1]})
    pending = verify_inventory(first_raw, pinned_digest=hashlib.sha256(first_raw).hexdigest(),
                               checkpoint=dispatch_checkpoint, registry=registry, archive=archive)
    require(len(pending["unresolved_actions"]) == 1 and pending["unresolved_actions"][0]["action_id"] == result["action_id"]
            and pending["unresolved_actions"][0]["outcome"] == "OPEN_DISPATCH"
            and not final["unresolved_actions"], "The signed inventory does not demonstrate reconciliation of the open dispatch")

    archived = [event for segment in segments for event in json.loads(archive.read(segment["digest"]))["events"]]
    exported = json.loads((directory / "studio-audit-export.json").read_bytes())
    require([event["digest"] for event in archived[:result["audit_events"]]]
            == [event["digest"] for event in exported["events"]], "The Studio export differs from the signed archive prefix")
    _signed_review(expected, receipt, profile, archived)

    if witness_origin is not None:
        import anyio

        reader = RemoteWitness(witness_origin, checkpoint.tenant_id, checkpoint.witness_id, registry,
                               token=os.environ[READ_TOKEN_ENV], ca_file=witness_ca)

        async def read_checkpoints():
            for expected_head in (dispatch_checkpoint, checkpoint):
                require(await reader.tree_checkpoint(expected_head.tree_size) == expected_head,
                        "Independent witness readback differs from the pinned checkpoints")

        anyio.run(read_checkpoints)
    return {
        **result, "signature_checked": True, "witness_checked": witness_origin is not None,
        "archive_readback_checked": True, "target_recreation_verified": True,
        "custody": {
            "scope": "fixture-local-file",
            "archive": "configured-readback" if archive_path is not None else "bundle-readback",
            "immutable_retention_qualified": False,
        },
        "initial_open_dispatches": pending["unresolved_actions"],
        "final_unresolved_actions": final["unresolved_actions"],
        "signed_head": final["checkpoint"], "signed_dispatch_head": pending["checkpoint"],
        "inventory_sha256": final["inventory_sha256"], "segments_verified": final["segments_verified"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--inventory-sha256", help="Inventory digest obtained separately from the bundle")
    parser.add_argument("--registry", type=Path, help="Separately trusted public witness registry")
    parser.add_argument("--checkpoint", type=Path, help="Separately retained final witness checkpoint")
    parser.add_argument("--archive", type=Path, help="Read from an explicitly configured local archive")
    parser.add_argument("--witness-origin", help="Perform an independent read against this HTTPS witness")
    parser.add_argument("--witness-ca", type=Path)
    args = parser.parse_args()
    signed_options = (args.inventory_sha256, args.registry, args.checkpoint, args.archive,
                      args.witness_origin, args.witness_ca)
    try:
        if any(option is not None for option in signed_options):
            if not (args.inventory_sha256 and args.registry and args.checkpoint):
                parser.error("Signed verification requires --inventory-sha256, --registry and --checkpoint")
            result = verify_signed_directory(
                args.directory, pinned_digest=args.inventory_sha256, registry_path=args.registry,
                checkpoint_path=args.checkpoint, archive_path=args.archive,
                witness_origin=args.witness_origin, witness_ca=args.witness_ca,
            )
        else:
            result = verify_directory(args.directory)
    except (ValueError, OSError, RuntimeError, KeyError) as error:
        parser.exit(1, f"Invoice evidence verification failed: {error}\n")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
