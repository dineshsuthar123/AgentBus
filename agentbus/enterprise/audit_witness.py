"""Produce independent Ed25519 receipts for monotone audit checkpoints."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import sqlite3
import sys
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key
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
KEY_STATES = ("active", "retired", "revoked")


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
    stream_id: Identifier | None = None
    status: Literal["active", "retired", "revoked"] = "active"

    @property
    def stream(self) -> str:
        return self.stream_id or self.witness_id


def _public_key_text(key: Ed25519PublicKey) -> str:
    return base64.b64encode(key.public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")


class WitnessRegistry:
    """Operator-pinned public keys, stable stream identities and intake status."""

    def __init__(self, registrations: Iterable[WitnessRegistration]):
        self.registrations: dict[tuple[str, str], WitnessRegistration] = {}
        self.verification_keys: WitnessKeys = {}
        self._streams: dict[tuple[str, str], list[WitnessRegistration]] = {}
        active: set[tuple[str, str]] = set()
        public_keys: set[tuple[str, str, str]] = set()
        for entry in registrations:
            raw = base64.b64decode(entry.public_key, validate=True)
            key = Ed25519PublicKey.from_public_bytes(raw)
            entry = entry.model_copy(update={"public_key": _public_key_text(key)})
            identity = (entry.tenant_id, entry.witness_id)
            stream = (entry.tenant_id, entry.stream)
            key_binding = (*stream, entry.public_key)
            if identity in self.registrations:
                raise ValueError("Duplicate witness identity for organization")
            if entry.status == "active" and stream in active:
                raise ValueError("A witness stream may have one active signing key")
            if key_binding in public_keys:
                raise ValueError("Witness key IDs within a stream require distinct keys")
            self.registrations[identity] = entry
            self._streams.setdefault(stream, []).append(entry)
            public_keys.add(key_binding)
            if entry.status == "active":
                active.add(stream)
            if entry.status != "revoked":
                self.verification_keys.setdefault(entry.tenant_id, {})[entry.witness_id] = key

    @classmethod
    def from_keys(cls, keys: WitnessKeys) -> WitnessRegistry:
        return cls(WitnessRegistration(
            tenant_id=tenant, witness_id=witness, public_key=_public_key_text(key),
        ) for tenant, entries in keys.items() for witness, key in entries.items())

    def members(self, selected: WitnessRegistration) -> tuple[WitnessRegistration, ...]:
        return tuple(self._streams[(selected.tenant_id, selected.stream)])


def load_witness_registry(path: str | Path | None) -> WitnessRegistry:
    if path is None:
        return WitnessRegistry(())
    with Path(path).open("rb") as source:
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError("Witness registration file exceeds 64 KiB")
    registrations = json.loads(data)
    if not isinstance(registrations, list) or len(registrations) > 250:
        raise ValueError("Witness registration file must be a list of at most 250 entries")
    return WitnessRegistry(WitnessRegistration.model_validate(record) for record in registrations)


def load_witness_keys(path: str | None) -> WitnessKeys:
    return load_witness_registry(path).verification_keys


@contextmanager
def _ledger(database: Path) -> Iterator[sqlite3.Connection]:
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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS signing_keys (
                tenant_id TEXT NOT NULL, witness_id TEXT NOT NULL, stream_id TEXT NOT NULL,
                public_key TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY (tenant_id,witness_id)
            )
            """
        )
        conn.execute("BEGIN IMMEDIATE")
        yield conn


class WitnessSigningKey(Protocol):
    def public_key(self) -> Ed25519PublicKey: ...
    def sign(self, data: bytes) -> bytes: ...


class WitnessLedger:
    def __init__(
        self, database: Path, key: WitnessSigningKey, tenant: str, witness_id: str, registry: WitnessRegistry,
    ):
        self.database = database
        self.key = key
        self.selected = registry.registrations.get((tenant, witness_id))
        if (
            self.selected is None or self.selected.status != "active"
            or self.selected.public_key != _public_key_text(key.public_key())
        ):
            raise ValueError("The witness requires the current registered signing key")
        self.members = registry.members(self.selected)
        # Stored predecessors were issued under protected ledger custody. Public
        # receipt intake still excludes revoked keys through WitnessRegistry.
        self._ledger_keys: WitnessKeys = {tenant: {
            member.witness_id: Ed25519PublicKey.from_public_bytes(base64.b64decode(member.public_key))
            for member in self.members
        }}

    def _bind_keys(self, conn: sqlite3.Connection) -> None:
        tenant = self.selected.tenant_id
        stream = self.selected.stream
        identities = {member.witness_id for member in self.members}
        bound = conn.execute(
            "SELECT witness_id FROM signing_keys WHERE tenant_id = ? AND stream_id = ?", (tenant, stream),
        )
        if any(row[0] not in identities for row in bound):
            raise ValueError("Witness registry omits a previously bound key")
        for member in self.members:
            existing = conn.execute(
                "SELECT stream_id,public_key,status FROM signing_keys WHERE tenant_id = ? AND witness_id = ?",
                (tenant, member.witness_id),
            ).fetchone()
            if existing is None:
                if member.witness_id != stream and conn.execute(
                    "SELECT 1 FROM checkpoints WHERE tenant_id = ? AND witness_id = ? LIMIT 1",
                    (tenant, member.witness_id),
                ).fetchone():
                    raise ValueError("A key with prior checkpoints cannot join a different witness stream")
                conn.execute("INSERT INTO signing_keys VALUES (?,?,?,?,?)",
                             (tenant, member.witness_id, stream, member.public_key, member.status))
            elif existing[:2] != (stream, member.public_key) or KEY_STATES.index(member.status) < KEY_STATES.index(existing[2]):
                raise ValueError("Witness key binding or status would roll back")
            elif existing[2] != member.status:
                conn.execute("UPDATE signing_keys SET status = ? WHERE tenant_id = ? AND witness_id = ?",
                             (member.status, tenant, member.witness_id))

    def prepare(self) -> None:
        with _ledger(self.database) as conn:
            self._bind_keys(conn)

    def _read(self, conn: sqlite3.Connection, sequence: int | None = None) -> AnchorReceipt | None:
        tenant = self.selected.tenant_id
        query = """
            SELECT a.sequence,a.digest,a.witness_id,a.receipt
            FROM checkpoints a JOIN signing_keys k USING (tenant_id,witness_id)
            WHERE a.tenant_id = ? AND k.stream_id = ?
            """
        params: tuple[str | int, ...] = (tenant, self.selected.stream)
        if sequence is not None:
            query += " AND a.sequence = ?"
            params += (sequence,)
        rows = conn.execute(query + " ORDER BY a.sequence DESC LIMIT 2", params).fetchall()
        if not rows:
            return None
        if len(rows) == 2 and rows[0][0] == rows[1][0]:
            raise ValueError("Witness ledger has conflicting checkpoints in one stream")
        result = AnchorReceipt.model_validate_json(rows[0][3])
        if (result.tenant_id, result.sequence, result.digest, result.witness_id) != (tenant, *rows[0][:3]) or not verify_receipt(
            result, self._ledger_keys,
        ):
            raise ValueError("The witness ledger receipt failed verification")
        return result

    def checkpoint(self, sequence: int | None = None) -> AnchorReceipt | None:
        with _ledger(self.database) as conn:
            self._bind_keys(conn)
            return self._read(conn, sequence)

    def append(self, challenge: AnchorChallenge) -> AnchorReceipt:
        if challenge.tenant_id != self.selected.tenant_id:
            raise ValueError("Audit checkpoint does not match the configured organization")
        with _ledger(self.database) as conn:
            self._bind_keys(conn)
            existing = self._read(conn, challenge.sequence)
            if existing is not None:
                if existing.digest != challenge.digest:
                    raise ValueError("Witness rejected a different digest for this checkpoint")
                return existing
            previous = self._read(conn)
            if previous is not None and challenge.sequence <= previous.sequence:
                raise ValueError("Witness rejected a checkpoint older than its current head")
            result = self._sign(challenge, previous)
            conn.execute(
                "INSERT INTO checkpoints VALUES (?,?,?,?,?)",
                (challenge.tenant_id, result.witness_id, challenge.sequence, challenge.digest, result.model_dump_json()),
            )
            return result

    def _sign(self, challenge: AnchorChallenge, previous: AnchorReceipt | None) -> AnchorReceipt:
        body = {
            **challenge.model_dump(mode="json"),
            "witness_id": self.selected.witness_id,
            "signed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "previous_sequence": previous.sequence if previous else None,
            "previous_digest": previous.digest if previous else None,
        }
        signature = base64.b64encode(self.key.sign(_signature_message(body))).decode("ascii")
        return AnchorReceipt.model_validate({**body, "signature": signature})


def attest(database: Path, key: Ed25519PrivateKey, witness_id: str, challenge: AnchorChallenge) -> AnchorReceipt:
    """Append a checkpoint to the standalone witness ledger or return its existing receipt."""
    registry = WitnessRegistry.from_keys({challenge.tenant_id: {witness_id: key.public_key()}})
    return WitnessLedger(database, key, challenge.tenant_id, witness_id, registry).append(challenge)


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
