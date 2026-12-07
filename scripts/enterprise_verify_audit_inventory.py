"""Verify a pinned audit inventory from an independently held archive export."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from agentbus.enterprise.audit_archive import ARCHIVE_ID, AuditArchive, LocalAuditArchive, verify_archive
from agentbus.enterprise.audit_merkle import AuditTreeReceipt, leaf_hash, parent_hash, verify_tree_receipt
from agentbus.enterprise.audit_witness import AuditDigest, AuditSequence, TenantId, WitnessRegistry, load_witness_registry
from agentbus.enterprise.models import Identifier, Input

MAX_INVENTORY_BYTES = 16 * 1024 * 1024
MAX_CHECKPOINT_BYTES = 4096
KNOWN_RESOLVED = {"VERIFIED_SUCCESS", "VERIFIED_FAILURE", "CONFLICT", "CANCELLED_BEFORE_EFFECT"}
KNOWN_UNRESOLVED = {"UNCERTAIN", "UNVERIFIABLE", "PARTIAL_SUCCESS"}


class Segment(Input):
    first_sequence: AuditSequence
    last_sequence: AuditSequence
    digest: AuditDigest


class Inventory(Input):
    version: Literal[1]
    tenant_id: TenantId
    witness_stream: Identifier
    segments: Annotated[list[Segment], Field(min_length=1, max_length=100_000)]


def _bounded_read(path: Path, maximum: int) -> bytes:
    with path.open("rb") as source:
        data = source.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError("Verification input exceeds its byte limit")
    return data


def _unique_json(data: bytes):
    def fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Verification input has duplicate JSON fields")
            result[key] = value
        return result

    return json.loads(data, object_pairs_hook=fields)


def _inventory(data: bytes, pinned_digest: str) -> Inventory:
    if (
        len(data) > MAX_INVENTORY_BYTES or ARCHIVE_ID.fullmatch(pinned_digest) is None
        or sha256(data).hexdigest() != pinned_digest
    ):
        raise ValueError("Audit inventory failed the operator's digest pin")
    try:
        body = _unique_json(data)
        if not isinstance(body, dict) or type(body.get("version")) is not int:
            raise ValueError("Audit inventory requires an integer version")
        return Inventory.model_validate(body)
    except (UnicodeError, json.JSONDecodeError, ValidationError, RecursionError):
        raise ValueError("Invalid versioned audit inventory") from None


def _validate_ranges(inventory: Inventory, tree_size: int) -> None:
    next_sequence = 1
    addresses = set()
    for segment in inventory.segments:
        if segment.digest in addresses:
            raise ValueError("Duplicate archive segment in audit inventory")
        if segment.first_sequence != next_sequence or not next_sequence <= segment.last_sequence <= tree_size:
            raise ValueError("Audit inventory ranges are missing, overlapping, out of order or beyond the pinned head")
        addresses.add(segment.digest)
        next_sequence = segment.last_sequence + 1
    if next_sequence != tree_size + 1:
        raise ValueError("Audit inventory ends before the pinned head")


class MerkleFrontier:
    """One completed subtree hash per occupied height in the current prefix."""

    def __init__(self):
        self._levels: list[bytes | None] = []

    def append(self, leaf: bytes) -> None:
        for level, left in enumerate(self._levels):
            if left is None:
                self._levels[level] = leaf
                return
            leaf = parent_hash(left, leaf)
            self._levels[level] = None
        self._levels.append(leaf)

    def root(self) -> str:
        root = None
        for subtree in self._levels:
            if subtree is not None:
                root = subtree if root is None else parent_hash(subtree, root)
        if root is None:
            raise ValueError("A pinned audit prefix requires at least one event")
        return root.hex()


class ActionOutcomes:
    """Track unmatched action permits and outcomes requiring review."""

    def __init__(self):
        self._open: dict[str, int] = {}
        self._unresolved: list[dict] = []

    def observe(self, event: dict) -> None:
        kind = event["kind"]
        if kind not in ("action.dispatch_permitted", "action.completed"):
            return
        action_id, sequence = event["target_id"], event["sequence"]
        if not isinstance(action_id, str) or not action_id:
            raise ValueError("Action lifecycle event lacks an action ID")
        if kind == "action.dispatch_permitted":
            self._open.setdefault(action_id, sequence)
            return
        self._open.pop(action_id, None)
        details = event["details"]
        outcome = details.get("outcome") if isinstance(details, dict) else None
        if not isinstance(outcome, str) or outcome not in KNOWN_RESOLVED | KNOWN_UNRESOLVED:
            outcome = "UNKNOWN_OUTCOME"
        if outcome not in KNOWN_RESOLVED:
            self._unresolved.append({"action_id": action_id, "sequence": sequence, "outcome": outcome})

    def unresolved(self) -> list[dict]:
        open_dispatches = [
            {"action_id": action_id, "sequence": sequence, "outcome": "OPEN_DISPATCH"}
            for action_id, sequence in self._open.items()
        ]
        return sorted(self._unresolved + open_dispatches, key=lambda entry: entry["sequence"])


def _freshness(checkpoint: AuditTreeReceipt, trusted_time: datetime | None, max_age_seconds: int | None) -> dict:
    if trusted_time is None and max_age_seconds is None:
        return {"status": "unchecked"}
    if trusted_time is None or trusted_time.utcoffset() is None or type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise ValueError("Freshness requires an explicit timezone-aware trusted time and a positive age limit")
    age = (trusted_time - checkpoint.signed_at).total_seconds()
    if not 0 <= age <= max_age_seconds:
        raise ValueError("Pinned checkpoint is stale or signed after the trusted time")
    return {"status": "checked", "age_seconds": age, "max_age_seconds": max_age_seconds,
            "trusted_time": trusted_time.isoformat()}


def verify_inventory(
    data: bytes,
    *,
    pinned_digest: str,
    checkpoint: AuditTreeReceipt,
    registry: WitnessRegistry,
    archive: AuditArchive,
    trusted_time: datetime | None = None,
    max_age_seconds: int | None = None,
) -> dict:
    inventory = _inventory(data, pinned_digest)
    tenant, stream = inventory.tenant_id, inventory.witness_stream
    if checkpoint.tenant_id != tenant or not verify_tree_receipt(checkpoint, registry, stream=stream):
        raise ValueError("Pinned checkpoint signature or stream binding failed")
    freshness = _freshness(checkpoint, trusted_time, max_age_seconds)
    _validate_ranges(inventory, checkpoint.tree_size)
    frontier, outcomes = MerkleFrontier(), ActionOutcomes()
    previous = None
    for segment in inventory.segments:
        try:
            contents = verify_archive(archive.read(segment.digest), segment.digest, registry, tenant=tenant, stream=stream)
        except (OSError, ValueError) as error:
            raise ValueError(f"Archive verification failed for sequences {segment.first_sequence}-{segment.last_sequence}") from error
        receipt = AuditTreeReceipt.model_validate(contents["receipt"])
        predecessor = AuditTreeReceipt.model_validate(contents["previous"]) if contents["previous"] is not None else None
        if predecessor != previous or receipt.tree_size != segment.last_sequence:
            raise ValueError("Archive segments do not join the declared ranges and signed predecessors")
        for event in contents["events"]:
            if type(event["sequence"]) is not int:
                raise ValueError("Archived event sequence must be an integer")
            frontier.append(leaf_hash(tenant, event["sequence"], event["digest"]))
            outcomes.observe(event)
        if frontier.root() != receipt.root:
            raise ValueError("Complete archived leaves do not reproduce the signed Merkle root")
        previous = receipt
    if previous != checkpoint:
        raise ValueError("The final archive receipt differs from the pinned checkpoint")
    return {
        "verified": True,
        "tenant_id": tenant,
        "witness_stream": stream,
        "inventory_sha256": pinned_digest,
        "segments_verified": len(inventory.segments),
        "range": {"first_sequence": 1, "last_sequence": checkpoint.tree_size},
        "checkpoint": checkpoint.model_dump(mode="json"),
        "freshness": freshness,
        "unresolved_actions": outcomes.unresolved(),
        "assurance": "Coverage is limited to the pin and declared stream. Signatures authenticate recorded statements.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--inventory-sha256", required=True, help="Inventory digest obtained through independent custody")
    parser.add_argument("--checkpoint", required=True, type=Path, help="Independently saved signed checkpoint")
    parser.add_argument("--registry", required=True, type=Path, help="Trusted witness public key registry")
    parser.add_argument("--archive", required=True, type=Path, help="Directory with content-addressed archive segments")
    parser.add_argument("--trusted-time", type=datetime.fromisoformat)
    parser.add_argument("--max-age-seconds", type=int)
    args = parser.parse_args()
    try:
        data = _bounded_read(args.inventory, MAX_INVENTORY_BYTES)
        try:
            checkpoint = AuditTreeReceipt.model_validate(_unique_json(_bounded_read(args.checkpoint, MAX_CHECKPOINT_BYTES)))
        except (UnicodeError, json.JSONDecodeError, ValidationError, RecursionError):
            raise ValueError("Invalid pinned checkpoint") from None
        try:
            registry = load_witness_registry(args.registry)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("Invalid trusted witness registry") from None
        report = verify_inventory(
            data, pinned_digest=args.inventory_sha256, checkpoint=checkpoint, registry=registry,
            archive=LocalAuditArchive(args.archive), trusted_time=args.trusted_time, max_age_seconds=args.max_age_seconds,
        )
    except (ValueError, OSError) as error:
        parser.exit(1, f"Audit inventory verification failed ({error})\n")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
