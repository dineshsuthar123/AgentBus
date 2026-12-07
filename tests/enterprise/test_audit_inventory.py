"""Exercise the standalone verifier against signed, locally held archive exports."""

from __future__ import annotations

import base64
import json
import sys
from datetime import datetime, timedelta, timezone
from functools import cache
from hashlib import sha256

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentbus.enterprise.audit_archive import LocalAuditArchive, canonical_json, verify_archive
from agentbus.enterprise.audit_merkle import (
    AuditTreeHead,
    AuditTreeProposal,
    AuditTreeReceipt,
    consistency_path,
    inclusion_path,
    leaf_hash,
    parent_hash,
    signature_message,
    tree_root,
)
from agentbus.enterprise.audit_witness import WitnessRegistry

from scripts.enterprise_verify_audit_inventory import main, verify_inventory

TENANT, STREAM = "inventory-tenant", "inventory-key"
SIGNED_AT = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def _signed(head, key, signed_at=SIGNED_AT):
    unsigned = {**head.model_dump(mode="json"), "witness_id": STREAM, "signed_at": signed_at.isoformat()}
    draft = AuditTreeReceipt.model_validate({**unsigned, "signature": base64.b64encode(bytes(64)).decode("ascii")})
    message = signature_message(draft.model_dump(mode="json", exclude={"signature"}))
    return draft.model_copy(update={"signature": base64.b64encode(key.sign(message)).decode("ascii")})


def _events(items):
    events, previous = [], ""
    for sequence, (kind, target, details) in enumerate(items, 1):
        event = {
            "tenant_id": TENANT, "sequence": sequence, "actor_id": "inventory-actor", "kind": kind,
            "target_id": target, "details": details, "previous_digest": previous, "created_at": SIGNED_AT.isoformat(),
        }
        previous = sha256(canonical_json(event)).hexdigest()
        events.append({**event, "digest": previous})
    return events


def _segment(archive, key, events, previous=None, *, phantom_leaf=False):
    start, finish = previous.tree_size if previous else 0, len(events)

    @cache
    def node(height, index):
        if height:
            return parent_hash(node(height - 1, index * 2), node(height - 1, index * 2 + 1))
        if phantom_leaf and index == 0:
            return sha256(b"invented first leaf").digest()
        return leaf_hash(TENANT, index + 1, events[index]["digest"])

    head = AuditTreeHead(
        tenant_id=TENANT, witness_stream=STREAM, tree_size=finish, root=tree_root(node, finish).hex(),
        last_digest=events[-1]["digest"],
    )
    receipt = _signed(head, key)
    proposal = AuditTreeProposal(
        head=head, previous_size=start, consistency=consistency_path(node, start, finish),
        last_inclusion=inclusion_path(node, finish - 1, finish),
    )
    body = {
        "version": 2, "proposal": proposal.model_dump(mode="json"),
        "receipt": receipt.model_dump(mode="json"), "previous": previous.model_dump(mode="json") if previous else None,
        "events": events[start:],
    }
    return {"first_sequence": start + 1, "last_sequence": finish, "digest": archive.write(canonical_json(body))}, receipt


def _inventory(entries):
    return canonical_json({"version": 1, "tenant_id": TENANT, "witness_stream": STREAM, "segments": entries})


@pytest.fixture
def evidence(tmp_path):
    key = Ed25519PrivateKey.generate()
    archive = LocalAuditArchive(tmp_path)
    registry = WitnessRegistry.from_keys({TENANT: {STREAM: key.public_key()}})
    events = _events([
        ("action.dispatch_permitted", "open", {}),
        ("action.dispatch_permitted", "uncertain", {}),
        ("action.dispatch_permitted", "known", {}),
        ("action.completed", "uncertain", {"outcome": "UNCERTAIN"}),
        ("action.completed", "known", {"outcome": "VERIFIED_SUCCESS"}),
        ("action.dispatch_permitted", "unverifiable", {}),
        ("action.completed", "unverifiable", {"outcome": "UNVERIFIABLE"}),
        ("action.dispatch_permitted", "partial", {}),
        ("action.completed", "partial", {"outcome": "PARTIAL_SUCCESS"}),
        ("action.dispatch_permitted", "unrecognized", {}),
        ("action.completed", "unrecognized", {"outcome": "FUTURE_UNKNOWN_STATE"}),
    ])
    entries, checkpoint = [], None
    for boundary in (3, 7, 11):
        entry, checkpoint = _segment(archive, key, events[:boundary], checkpoint)
        entries.append(entry)
    return archive, registry, entries, checkpoint, key


def _verify(evidence, *, data=None, **options):
    archive, registry, entries, checkpoint, _ = evidence
    if data is None:
        data = _inventory(entries)
    params = {
        "archive": archive, "registry": registry, "checkpoint": checkpoint, "pinned_digest": sha256(data).hexdigest(),
        **options,
    }
    return verify_inventory(data, **params)


def test_full_inventory_checks_all_signed_segments_and_preserves_unresolved_actions(evidence):
    result = _verify(evidence, trusted_time=SIGNED_AT + timedelta(seconds=30), max_age_seconds=30)
    assert result["verified"] is True
    assert result["range"] == {"first_sequence": 1, "last_sequence": 11}
    assert result["segments_verified"] == 3
    assert result["freshness"]["age_seconds"] == 30
    assert result["unresolved_actions"] == [
        {"action_id": "open", "sequence": 1, "outcome": "OPEN_DISPATCH"},
        {"action_id": "uncertain", "sequence": 4, "outcome": "UNCERTAIN"},
        {"action_id": "unverifiable", "sequence": 7, "outcome": "UNVERIFIABLE"},
        {"action_id": "partial", "sequence": 9, "outcome": "PARTIAL_SUCCESS"},
        {"action_id": "unrecognized", "sequence": 11, "outcome": "UNKNOWN_OUTCOME"},
    ]


@pytest.mark.parametrize(("mode", "message"), [
    ("duplicate", "Duplicate archive segment"),
    ("gap", "ranges are missing"),
    ("overlap", "ranges are missing"),
    ("out-of-order", "ranges are missing"),
    ("short", "ends before the pinned head"),
    ("different-segment", "do not join"),
])
def test_inventory_rejects_invalid_portions_of_a_pinned_prefix(evidence, mode, message):
    _, _, entries, _, _ = evidence
    first, middle, last = entries
    changed = {
        "duplicate": [first, first, middle, last],
        "gap": [first, last],
        "overlap": [first, {**middle, "first_sequence": 2}, last],
        "out-of-order": [middle, first, last],
        "short": [first, middle],
        "different-segment": [{**first, "last_sequence": 2}, {**middle, "first_sequence": 3}, last],
    }
    with pytest.raises(ValueError, match=message):
        _verify(evidence, data=_inventory(changed[mode]))


@pytest.mark.parametrize("corruption", ["missing", "changed-bytes", "changed-signed-content"])
def test_archive_missing_or_changed_bytes_fail_closed(evidence, corruption):
    archive, _, entries, _, _ = evidence
    first, *remaining = entries
    digest = first["digest"]
    path = archive.directory / f"{digest}.json"
    if corruption == "missing":
        path.unlink()
    elif corruption == "changed-bytes":
        path.write_bytes(path.read_bytes() + b" ")
    else:
        body = json.loads(archive.read(digest))
        body["events"][1]["details"] = {"fake": True}
        first = {**first, "digest": archive.write(canonical_json(body))}
    with pytest.raises(ValueError, match="Archive verification failed for sequences 1-3"):
        _verify(evidence, data=_inventory([first, *remaining]))


def test_full_reconstruction_detects_a_signed_root_with_an_unarchived_nonfinal_leaf(evidence):
    archive, registry, _, _, key = evidence
    entry, checkpoint = _segment(archive, key, _events([("test", "one", {}), ("test", "two", {})]), phantom_leaf=True)
    digest = entry["digest"]
    assert verify_archive(archive.read(digest), digest, registry, tenant=TENANT, stream=STREAM)
    with pytest.raises(ValueError, match="Complete archived leaves"):
        _verify(evidence, data=_inventory([entry]), checkpoint=checkpoint)


def test_out_of_band_inventory_hash_and_signed_head_are_both_required(evidence):
    _, _, _, checkpoint, key = evidence
    with pytest.raises(ValueError, match="operator's digest pin"):
        _verify(evidence, pinned_digest="a" * 64)
    with pytest.raises(ValueError, match="checkpoint signature"):
        _verify(evidence, checkpoint=checkpoint.model_copy(update={"root": "b" * 64}))
    head = AuditTreeHead.model_validate(checkpoint.model_dump(include=set(AuditTreeHead.model_fields)))
    alternate = _signed(head, key, signed_at=SIGNED_AT + timedelta(seconds=1))
    with pytest.raises(ValueError, match="differs from the pinned checkpoint"):
        _verify(evidence, checkpoint=alternate)


@pytest.mark.parametrize(("clock", "window", "message"), [
    (SIGNED_AT + timedelta(seconds=11), 10, "stale or signed after"),
    (SIGNED_AT - timedelta(seconds=1), 10, "stale or signed after"),
    (SIGNED_AT.replace(tzinfo=None), 10, "timezone-aware trusted time"),
    (SIGNED_AT, None, "positive age limit"),
    (None, 10, "timezone-aware trusted time"),
])
def test_freshness_uses_explicit_clock_only(evidence, clock, window, message):
    with pytest.raises(ValueError, match=message):
        _verify(evidence, trusted_time=clock, max_age_seconds=window)


def test_inventory_cli_reads_public_registry_and_local_archive(evidence, tmp_path, monkeypatch, capsys):
    archive, registry, entries, checkpoint, _ = evidence
    inventory_path, registry_path, checkpoint_path = (tmp_path / name for name in ("inventory.json", "keys.json", "head.json"))
    data = _inventory(entries)
    inventory_path.write_bytes(data)
    registry_path.write_bytes(canonical_json([entry.model_dump(mode="json") for entry in registry.registrations.values()]))
    checkpoint_path.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "verify-inventory", "--inventory", str(inventory_path), "--inventory-sha256", sha256(data).hexdigest(),
        "--registry", str(registry_path), "--checkpoint", str(checkpoint_path), "--archive", str(archive.directory),
    ])
    main()
    output = json.loads(capsys.readouterr().out)
    assert output["verified"] is True
    assert output["freshness"] == {"status": "unchecked"}
