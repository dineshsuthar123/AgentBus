"""Content-addressed audit archive with independent segment verification."""

from __future__ import annotations

import json
import os
import re
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from .audit import verify_events
from .audit_merkle import AuditTreeProposal, AuditTreeReceipt, proposal_extends, receipt_head, verify_tree_receipt
from .audit_witness import WitnessRegistry

MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
ARCHIVE_EVENT_BYTES = MAX_ARCHIVE_BYTES - 32 * 1024
ARCHIVE_ID = re.compile(r"^[a-f0-9]{64}$")


def canonical_json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


class AuditArchive(Protocol):
    def write(self, data: bytes) -> str: ...
    def read(self, digest: str) -> bytes: ...


class LocalAuditArchive:
    """An append-only file adapter for an operator-owned archive mount."""

    def __init__(self, directory: Path):
        self.directory = directory.resolve(strict=True)
        if not self.directory.is_dir():
            raise ValueError("The configured archive must be an existing directory")

    def write(self, data: bytes) -> str:
        if len(data) > MAX_ARCHIVE_BYTES:
            raise ValueError("Audit archive segment exceeds its byte limit")
        digest = sha256(data).hexdigest()
        target = self.directory / f"{digest}.json"
        staged = None
        try:
            with NamedTemporaryFile(dir=self.directory, prefix=".audit-", delete=False) as output:
                staged = Path(output.name)
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(staged, target)
            except FileExistsError:
                pass
            if self.read(digest) != data:
                raise ValueError("Existing audit archive content conflicts with publication")
            if os.name == "posix":
                directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        return digest

    def read(self, digest: str) -> bytes:
        if ARCHIVE_ID.fullmatch(digest) is None:
            raise ValueError("Malformed audit archive content address")
        with (self.directory / f"{digest}.json").open("rb") as source:
            data = source.read(MAX_ARCHIVE_BYTES + 1)
        if len(data) > MAX_ARCHIVE_BYTES or sha256(data).hexdigest() != digest:
            raise ValueError("Audit archive segment failed digest verification")
        return data


def verify_archive(
    payload: bytes, digest: str, registry: WitnessRegistry, *, tenant: str, stream: str,
) -> dict:
    if len(payload) > MAX_ARCHIVE_BYTES or sha256(payload).hexdigest() != digest:
        raise ValueError("Audit archive segment failed digest verification")
    try:
        body = json.loads(payload)
        if set(body) != {"version", "proposal", "previous", "receipt", "events"} or body["version"] != 2:
            raise ValueError("Invalid archive contract version")
        if payload != canonical_json(body):
            raise ValueError("Audit archive segment is not canonically encoded")
        proposal = AuditTreeProposal.model_validate(body["proposal"])
        receipt = AuditTreeReceipt.model_validate(body["receipt"])
        previous = AuditTreeReceipt.model_validate(body["previous"]) if body["previous"] is not None else None
        events = body["events"]
        if not isinstance(events, list) or len(events) != receipt.tree_size - proposal.previous_size:
            raise ValueError("Audit archive segment does not contain the complete interval")
        if (receipt.tenant_id, receipt.witness_stream) != (tenant, stream) or receipt_head(receipt) != proposal.head:
            raise ValueError("Audit archive receipt is for a different stream or checkpoint")
        if not verify_tree_receipt(receipt, registry, stream=stream) or (
            previous is not None and not verify_tree_receipt(previous, registry, stream=stream)
        ) or not proposal_extends(proposal, previous):
            raise ValueError("Audit archive witness or consistency proof failed verification")
        if any(event["tenant_id"] != tenant for event in events) or events[-1]["digest"] != receipt.last_digest:
            raise ValueError("Audit archive entry is from a different stream or incomplete end")
        if not verify_events(events, after=proposal.previous_size, previous_digest=previous.last_digest if previous else ""):
            raise ValueError("Audit archive entries failed canonical digest-chain verification")
    except (KeyError, TypeError, IndexError, RecursionError) as error:
        raise ValueError("Malformed audit archive segment") from error
    return body
