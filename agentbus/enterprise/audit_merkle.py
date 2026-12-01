"""Versioned audit tree commitments and independent proof verification."""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from hashlib import sha256
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from pydantic import AwareDatetime, Field, model_validator

from .audit import digest_json
from .audit_witness import AuditDigest, AuditSequence, SignedBytes, TenantId, WitnessRegistry
from .models import Identifier, Input

MAX_SEQUENCE = 2**63 - 1
EMPTY_ROOT = sha256(b"").digest()
SIGNATURE_DOMAIN = b"syndra.audit.tree.ed25519.v2\x00"
Node = Callable[[int, int], bytes]
Proof = Annotated[list[AuditDigest], Field(max_length=64)]
TreeFloor = Annotated[int, Field(strict=True, ge=0, le=MAX_SEQUENCE)]


class AuditTreeHead(Input):
    version: Literal[2] = 2
    tenant_id: TenantId
    witness_stream: Identifier
    tree_size: AuditSequence
    root: AuditDigest
    last_digest: AuditDigest


class AuditTreeReceipt(AuditTreeHead):
    witness_id: Identifier
    signed_at: AwareDatetime
    signature: SignedBytes


class AuditTreeProposal(Input):
    head: AuditTreeHead
    previous_size: TreeFloor
    consistency: Proof
    last_inclusion: Proof

    @model_validator(mode="after")
    def growing_tree(self):
        if self.previous_size >= self.head.tree_size or (not self.previous_size and self.consistency):
            raise ValueError("A checkpoint must extend a smaller tree")
        return self


def leaf_hash(tenant: str, sequence: int, event_digest: str) -> bytes:
    payload = digest_json({
        "version": 2, "tenant_id": tenant, "sequence": sequence, "event_digest": event_digest,
    })
    return sha256(b"\x00" + bytes.fromhex(payload)).digest()


def parent_hash(left: bytes, right: bytes) -> bytes:
    return sha256(b"\x01" + left + right).digest()


def _split(size: int) -> int:
    return 1 << ((size - 1).bit_length() - 1)


def _range_root(node: Node, offset: int, size: int) -> bytes:
    if size == 0:
        return EMPTY_ROOT
    if size & (size - 1) == 0:
        return node(size.bit_length() - 1, offset // size)
    left = _split(size)
    return parent_hash(_range_root(node, offset, left), _range_root(node, offset + left, size - left))


def tree_root(node: Node, size: int) -> bytes:
    if not 0 <= size <= MAX_SEQUENCE:
        raise ValueError("Invalid audit tree size")
    return _range_root(node, 0, size)


def inclusion_path(node: Node, index: int, size: int) -> list[str]:
    if not 0 <= index < size <= MAX_SEQUENCE:
        raise ValueError("Leaf index is outside the audit tree")

    def path(offset: int, count: int) -> list[str]:
        if count == 1:
            return []
        left = _split(count)
        if index < offset + left:
            return path(offset, left) + [_range_root(node, offset + left, count - left).hex()]
        return path(offset + left, count - left) + [_range_root(node, offset, left).hex()]

    return path(0, size)


def consistency_path(node: Node, previous: int, size: int) -> list[str]:
    if not 0 <= previous <= size <= MAX_SEQUENCE:
        raise ValueError("Sizes must describe successive prefixes of the audit tree")
    if previous == 0 or previous == size:
        return []

    def path(offset: int, old: int, count: int, known: bool) -> list[str]:
        if old == count:
            return [] if known else [_range_root(node, offset, old).hex()]
        left = _split(count)
        if old <= left:
            return path(offset, old, left, known) + [_range_root(node, offset + left, count - left).hex()]
        return path(offset + left, old - left, count - left, False) + [_range_root(node, offset, left).hex()]

    return path(0, previous, size, True)


def _proof_bytes(proof: Sequence[str]) -> list[bytes]:
    if len(proof) > 64:
        raise ValueError("Audit proof is too long")
    if any(len(digest) != 64 or digest.lower() != digest for digest in proof):
        raise ValueError("Audit proof contains a malformed node")
    nodes = [bytes.fromhex(digest) for digest in proof]
    if any(len(node) != 32 for node in nodes):
        raise ValueError("Audit proof node must be a SHA-256 digest")
    return nodes


def verify_inclusion(leaf: bytes, index: int, size: int, proof: Sequence[str], root: str) -> bool:
    if not 0 <= index < size <= MAX_SEQUENCE or len(leaf) != 32:
        return False
    try:
        siblings = iter(_proof_bytes(proof))

        def fold(position: int, count: int) -> bytes:
            if count == 1:
                return leaf
            left = _split(count)
            if position < left:
                return parent_hash(fold(position, left), next(siblings))
            right_hash = fold(position - left, count - left)
            return parent_hash(next(siblings), right_hash)

        calculated = fold(index, size)
        return next(siblings, None) is None and calculated.hex() == root
    except (StopIteration, ValueError):
        return False


def verify_consistency(previous: int, size: int, old_root: str, new_root: str, proof: Sequence[str]) -> bool:
    if not 0 <= previous <= size <= MAX_SEQUENCE:
        return False
    try:
        _proof_bytes([old_root, new_root])
    except ValueError:
        return False
    if previous == 0:
        return old_root == EMPTY_ROOT.hex() and not proof and (size != 0 or old_root == new_root)
    if previous == size:
        return old_root == new_root and not proof
    try:
        siblings = iter(_proof_bytes(proof))
        old_index, new_index = previous - 1, size - 1
        while old_index & 1:
            old_index >>= 1
            new_index >>= 1
        old = new = next(siblings) if old_index else _proof_bytes([old_root])[0]
        for sibling in siblings:
            if not new_index:
                return False
            if old_index & 1 or old_index == new_index:
                old, new = parent_hash(sibling, old), parent_hash(sibling, new)
                while old_index and old_index & 1 == 0:
                    old_index >>= 1
                    new_index >>= 1
            else:
                new = parent_hash(new, sibling)
            old_index >>= 1
            new_index >>= 1
        return new_index == 0 and old.hex() == old_root and new.hex() == new_root
    except (StopIteration, ValueError):
        return False


def signature_message(unsigned: dict) -> bytes:
    return SIGNATURE_DOMAIN + bytes.fromhex(digest_json(unsigned))


def receipt_head(receipt: AuditTreeReceipt) -> AuditTreeHead:
    return AuditTreeHead.model_validate(receipt.model_dump(include=set(AuditTreeHead.model_fields)))


def verify_tree_receipt(receipt: AuditTreeReceipt, registry: WitnessRegistry, *, stream: str) -> bool:
    registration = registry.registrations.get((receipt.tenant_id, receipt.witness_id))
    key = registry.verification_keys.get(receipt.tenant_id, {}).get(receipt.witness_id)
    if registration is None or key is None or not registration.stream == receipt.witness_stream == stream:
        return False
    return verify_tree_signature(receipt, key)


def verify_tree_signature(receipt: AuditTreeReceipt, key) -> bool:
    try:
        unsigned = receipt.model_dump(mode="json", exclude={"signature"})
        key.verify(base64.b64decode(receipt.signature, validate=True), signature_message(unsigned))
    except (InvalidSignature, ValueError):
        return False
    return True


def proposal_extends(proposal: AuditTreeProposal, previous: AuditTreeReceipt | None) -> bool:
    head = proposal.head
    if previous is None:
        if proposal.previous_size:
            return False
        old_root = EMPTY_ROOT.hex()
    else:
        if (previous.tenant_id, previous.witness_stream, previous.tree_size) != (
            head.tenant_id, head.witness_stream, proposal.previous_size,
        ):
            return False
        old_root = previous.root
    return verify_consistency(proposal.previous_size, head.tree_size, old_root, head.root, proposal.consistency) and (
        verify_inclusion(
            leaf_hash(head.tenant_id, head.tree_size, head.last_digest),
            head.tree_size - 1, head.tree_size, proposal.last_inclusion, head.root,
        )
    )
