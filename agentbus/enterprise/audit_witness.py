"""Produce independent Ed25519 receipts for monotone audit checkpoints."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from .audit import digest_json
from .db import TENANT_PATTERN
from .models import Identifier, Input


TenantId = Annotated[str, StringConstraints(pattern=f"^{TENANT_PATTERN}$")]
AuditSequence = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
AuditDigest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
SignedBytes = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9+/]{86}==$")]
WitnessKeys = dict[str, dict[str, Ed25519PublicKey]]
SIGNATURE_DOMAIN = b"syndra.audit.anchor.ed25519.v1\x00"


class AnchorChallenge(Input):
    version: Literal[1] = 1
    tenant_id: TenantId
    sequence: AuditSequence
    digest: AuditDigest


class AnchorReceipt(AnchorChallenge):
    witness_id: Identifier
    signed_at: AwareDatetime
    previous_sequence: AuditSequence | None = None
    previous_digest: AuditDigest | None = None
    signature: SignedBytes

    @model_validator(mode="after")
    def validate_previous(self):
        if (self.previous_sequence is None) != (self.previous_digest is None):
            raise ValueError("Previous sequence and digest are required together")
        if self.previous_sequence is not None and self.previous_sequence >= self.sequence:
            raise ValueError("Previous sequence must precede this checkpoint")
        return self


def _signature_message(receipt: dict) -> bytes:
    return SIGNATURE_DOMAIN + bytes.fromhex(digest_json(receipt))


def verify_receipt(receipt: AnchorReceipt, keys: WitnessKeys) -> bool:
    key = keys.get(receipt.tenant_id, {}).get(receipt.witness_id)
    if key is None:
        return False
    try:
        body = receipt.model_dump(mode="json", exclude={"signature"})
        key.verify(base64.b64decode(receipt.signature, validate=True), _signature_message(body))
    except (InvalidSignature, binascii.Error, ValueError):
        return False
    return True


class WitnessRegistration(Input):
    tenant_id: TenantId
    witness_id: Identifier
    public_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9+/]{43}=$")]


def load_witness_keys(path: str | None) -> WitnessKeys:
    result: WitnessKeys = {}
    if path is None:
        return result
    with Path(path).open("rb") as source:
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError("Witness registration file exceeds 64 KiB")
    registrations = json.loads(data)
    if not isinstance(registrations, list) or len(registrations) > 250:
        raise ValueError("Witness registration file must be a list of at most 250 entries")
    for record in registrations:
        registration = WitnessRegistration.model_validate(record)
        keys = result.setdefault(registration.tenant_id, {})
        if registration.witness_id in keys:
            raise ValueError("Duplicate witness identity for organization")
        raw = base64.b64decode(registration.public_key, validate=True)
        keys[registration.witness_id] = Ed25519PublicKey.from_public_bytes(raw)
    return result


def attest(
    database: Path, key: Ed25519PrivateKey, witness_id: str, challenge: AnchorChallenge,
) -> AnchorReceipt:
    """Append a checkpoint to the witness ledger, or return its existing receipt."""
    with closing(sqlite3.connect(database, timeout=10)) as conn, conn:
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS checkpoints (
                tenant_id TEXT NOT NULL, witness_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                digest TEXT NOT NULL, receipt TEXT NOT NULL,
                PRIMARY KEY (tenant_id,witness_id,sequence)
            )
            """
        )
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT digest,receipt FROM checkpoints WHERE tenant_id = ? AND witness_id = ? AND sequence = ?
            """,
            (challenge.tenant_id, witness_id, challenge.sequence),
        ).fetchone()
        if existing:
            if existing[0] != challenge.digest:
                raise ValueError("Witness rejected a different digest for this checkpoint")
            result = AnchorReceipt.model_validate_json(existing[1])
            if (result.tenant_id, result.sequence, result.digest) != (
                challenge.tenant_id, challenge.sequence, challenge.digest,
            ) or not verify_receipt(result, {challenge.tenant_id: {witness_id: key.public_key()}}):
                raise ValueError("The witness ledger receipt failed verification under this key")
            return result
        previous = conn.execute(
            """
            SELECT sequence,digest,receipt FROM checkpoints WHERE tenant_id = ? AND witness_id = ?
            ORDER BY sequence DESC LIMIT 1
            """,
            (challenge.tenant_id, witness_id),
        ).fetchone()
        if previous:
            if challenge.sequence <= previous[0]:
                raise ValueError("Witness rejected a checkpoint older than its current head")
            last = AnchorReceipt.model_validate_json(previous[2])
            if (last.tenant_id, last.sequence, last.digest) != (challenge.tenant_id, *previous[:2]) or not verify_receipt(
                last, {challenge.tenant_id: {witness_id: key.public_key()}},
            ):
                raise ValueError("The witness ledger head failed verification under this key")
        body = {
            **challenge.model_dump(mode="json"),
            "witness_id": witness_id,
            "signed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "previous_sequence": previous[0] if previous else None,
            "previous_digest": previous[1] if previous else None,
        }
        signature = base64.b64encode(key.sign(_signature_message(body))).decode("ascii")
        result = AnchorReceipt.model_validate({**body, "signature": signature})
        conn.execute(
            "INSERT INTO checkpoints VALUES (?,?,?,?,?)",
            (challenge.tenant_id, witness_id, challenge.sequence, challenge.digest, result.model_dump_json()),
        )
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--private-key", required=True, type=Path)
    parser.add_argument("--tenant", required=True, help="Organization authorized to use this witness invocation")
    parser.add_argument("--witness-id", required=True)
    args = parser.parse_args()
    try:
        key = load_pem_private_key(args.private_key.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("The independent witness requires a PEM Ed25519 private key")
        wire = sys.stdin.buffer.read(4097)
        if len(wire) > 4096:
            raise ValueError("Audit checkpoint challenge exceeds 4 KiB")
        request = AnchorChallenge.model_validate_json(wire)
        if request.tenant_id != args.tenant:
            raise ValueError("Audit checkpoint does not match the configured organization")
        print(attest(args.ledger, key, args.witness_id, request).model_dump_json())
    except (ValueError, TypeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Audit witness rejected the checkpoint: {exc}\n")


if __name__ == "__main__":
    main()
