"""Build bounded checkpoint batches from the committed audit ledger."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
from functools import cache

from psycopg.types.json import Jsonb

from .audit import lock_organization, verify_events
from .audit_archive import ARCHIVE_EVENT_BYTES, canonical_json
from .audit_merkle import (
    AuditTreeHead,
    AuditTreeProposal,
    AuditTreeReceipt,
    consistency_path,
    inclusion_path,
    leaf_hash,
    parent_hash,
    proposal_extends,
    receipt_head,
    tree_root,
    verify_tree_receipt,
)
from .audit_witness import WitnessRegistry

MAX_BATCH = 256


@dataclass(frozen=True)
class PendingCheckpoint:
    proposal: AuditTreeProposal
    previous: AuditTreeReceipt | None
    events: tuple[dict, ...]

    def archive(self, receipt: AuditTreeReceipt) -> bytes:
        return canonical_json({
            "version": 2,
            "proposal": self.proposal.model_dump(mode="json"),
            "previous": self.previous.model_dump(mode="json") if self.previous else None,
            "receipt": receipt.model_dump(mode="json"),
            "events": self.events,
        })


def enroll(conn, tenant: str, stream: str, registry: WitnessRegistry) -> None:
    if not any(entry.tenant_id == tenant and entry.stream == stream and entry.status == "active"
               for entry in registry.registrations.values()):
        raise ValueError("Enrollment requires a configured active witness stream")
    organization = lock_organization(conn, tenant)
    if organization is None or not organization["enabled"]:
        raise ValueError("Cannot enroll an unknown or disabled organization")
    existing = conn.execute("SELECT witness_stream FROM audit_merkle_streams WHERE tenant_id = %s", (tenant,)).fetchone()
    if existing:
        if existing["witness_stream"] != stream:
            raise ValueError("Organization is already enrolled with a different witness stream")
        return
    retained = conn.execute("SELECT retired_through FROM audit_retention_state WHERE tenant_id = %s", (tenant,)).fetchone()
    if retained and retained["retired_through"]:
        raise ValueError("The original audit prefix must be available before Merkle enrollment")
    conn.execute("INSERT INTO audit_merkle_streams (tenant_id,witness_stream) VALUES (%s,%s)", (tenant, stream))


def _load_nodes(conn, tenant: str):
    @cache
    def lookup(height: int, offset: int) -> bytes:
        row = conn.execute(
            "SELECT digest FROM audit_merkle_nodes WHERE tenant_id = %s AND height = %s AND node_index = %s",
            (tenant, height, offset),
        ).fetchone()
        if row is None:
            raise ValueError("A required audit proof node is missing")
        return bytes(row["digest"])

    return lookup


def _append_nodes(conn, tenant: str, events: list[dict]) -> None:
    lookup = _load_nodes(conn, tenant)
    added: dict[tuple[int, int], bytes] = {}
    for event in events:
        position = event["sequence"] - 1
        level = 0
        current = leaf_hash(tenant, event["sequence"], event["digest"])
        added[(level, position)] = current
        while position & 1:
            previous = added.get((level, position - 1))
            if previous is None:
                previous = lookup(level, position - 1)
            current = parent_hash(previous, current)
            position >>= 1
            level += 1
            added[(level, position)] = current
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO audit_merkle_nodes (tenant_id,height,node_index,digest) VALUES (%s,%s,%s,%s)",
            ((tenant, height, index, value) for (height, index), value in added.items()),
        )


def _receipt(conn, tenant: str, size: int, stream: str, registry: WitnessRegistry) -> AuditTreeReceipt | None:
    if not size:
        return None
    row = conn.execute(
        "SELECT receipt FROM audit_merkle_publications WHERE tenant_id = %s AND tree_size = %s", (tenant, size),
    ).fetchone()
    if row is None:
        raise ValueError("Published audit checkpoint receipt is missing")
    result = AuditTreeReceipt.model_validate(row["receipt"])
    if (result.tenant_id, result.tree_size) != (tenant, size) or not verify_tree_receipt(result, registry, stream=stream):
        raise ValueError("Published audit checkpoint receipt is invalid or untrusted")
    return result


def _events(conn, tenant: str, first: int, last: int, *, pending: bool) -> tuple[list[dict], tuple[dict, ...]]:
    rows = conn.execute(
        """
        SELECT tenant_id,sequence,actor_id,kind,target_id,details,created_at,digest,previous_digest
        FROM audit_events WHERE tenant_id = %s AND sequence BETWEEN %s AND %s ORDER BY sequence
        """,
        (tenant, first, last),
    ).fetchall()
    if len(rows) != last - first + 1:
        raise ValueError("Audit ledger is missing events in the bounded checkpoint interval")
    archive = []
    remaining = ARCHIVE_EVENT_BYTES
    for row in rows:
        event = {**row, "created_at": row["created_at"].astimezone(timezone.utc).isoformat()}
        cost = len(canonical_json(event)) + 1
        if cost > remaining:
            if pending or not archive:
                raise ValueError("Audit checkpoint exceeds the configured archive byte limit")
            break
        archive.append(event)
        remaining -= cost
    return rows[:len(archive)], tuple(archive)


def prepare(
    conn, tenant: str, stream: str, registry: WitnessRegistry, *, batch_size: int = MAX_BATCH,
) -> PendingCheckpoint | None:
    if not 1 <= batch_size <= MAX_BATCH:
        raise ValueError("Invalid audit checkpoint batch size")
    state = conn.execute("SELECT * FROM audit_merkle_streams WHERE tenant_id = %s FOR UPDATE", (tenant,)).fetchone()
    if state is None or state["witness_stream"] != stream:
        raise ValueError("An enrolled organization and witness stream are required")
    head = conn.execute(
        "SELECT audit_sequence,audit_digest FROM organizations WHERE id = %s", (tenant,),
    ).fetchone()
    previous_size, indexed = state["published_size"], state["indexed_size"]
    if head is None or head["audit_sequence"] < indexed:
        raise ValueError("Audit ledger head is behind its checkpoint index")
    pending = indexed > previous_size
    upper = indexed if pending else min(head["audit_sequence"], indexed + batch_size)
    if upper == previous_size:
        if head["audit_digest"] != state["indexed_digest"]:
            raise ValueError("Audit ledger head conflicts with the checkpoint index")
        return None
    previous = _receipt(conn, tenant, previous_size, stream, registry)
    rows, archive = _events(conn, tenant, previous_size + 1, upper, pending=pending)
    if not verify_events(rows, after=previous_size, previous_digest=previous.last_digest if previous else ""):
        raise ValueError("Audit ledger checkpoint source failed canonical digest-chain verification")
    end = rows[-1]
    size, final_digest = end["sequence"], end["digest"]
    if size == head["audit_sequence"] and final_digest != head["audit_digest"]:
        raise ValueError("Audit ledger checkpoint disagrees with its authoritative head")
    if pending and final_digest != state["indexed_digest"]:
        raise ValueError("Pending audit index no longer matches the source ledger")
    if not pending:
        _append_nodes(conn, tenant, rows)
        conn.execute(
            "UPDATE audit_merkle_streams SET indexed_size = %s,indexed_digest = %s WHERE tenant_id = %s",
            (size, final_digest, tenant),
        )
    node = _load_nodes(conn, tenant)
    proposal = AuditTreeProposal(
        head=AuditTreeHead(tenant_id=tenant, witness_stream=stream, tree_size=size,
                           root=tree_root(node, size).hex(), last_digest=final_digest),
        previous_size=previous_size,
        consistency=consistency_path(node, previous_size, size),
        last_inclusion=inclusion_path(node, size - 1, size),
    )
    if not proposal_extends(proposal, previous):
        raise ValueError("Audit index could not establish a consistent checkpoint extension")
    return PendingCheckpoint(proposal, previous, archive)


def complete(
    conn, pending: PendingCheckpoint, receipt: AuditTreeReceipt, digest: str, registry: WitnessRegistry,
) -> None:
    head = pending.proposal.head
    if not verify_tree_receipt(receipt, registry, stream=head.witness_stream) or receipt_head(receipt) != head:
        raise ValueError("Cannot complete a publication with a different or untrusted receipt")
    state = conn.execute(
        "SELECT * FROM audit_merkle_streams WHERE tenant_id = %s FOR UPDATE", (head.tenant_id,),
    ).fetchone()
    if state is None or state["witness_stream"] != head.witness_stream:
        raise ValueError("Audit stream changed during publication")
    if state["published_size"] >= head.tree_size:
        existing = conn.execute(
            "SELECT archive_digest,receipt FROM audit_merkle_publications WHERE tenant_id = %s AND tree_size = %s",
            (head.tenant_id, head.tree_size),
        ).fetchone()
        if existing and existing["archive_digest"] == digest and existing["receipt"] == receipt.model_dump(mode="json"):
            return
        raise ValueError("Completed audit publication conflicts with the retried generation")
    if (state["published_size"], state["indexed_size"], state["indexed_digest"]) != (
        pending.proposal.previous_size, head.tree_size, head.last_digest,
    ) or tree_root(_load_nodes(conn, head.tenant_id), head.tree_size).hex() != head.root:
        raise ValueError("Audit stream changed during publication")
    conn.execute(
        """
        INSERT INTO audit_merkle_publications (tenant_id,tree_size,previous_size,archive_digest,receipt)
        VALUES (%s,%s,%s,%s,%s)
        """,
        (head.tenant_id, head.tree_size, pending.proposal.previous_size, digest, Jsonb(receipt.model_dump(mode="json"))),
    )
    conn.execute(
        "UPDATE audit_merkle_streams SET published_size = %s WHERE tenant_id = %s", (head.tree_size, head.tenant_id),
    )


# Publication advances only after a verified signature, an independent witness
# read and a verified archive read. Partial attempts may exist outside this ledger.
CHECKPOINT_STATUS_SQL = """
    SELECT s.witness_stream,s.published_size,s.indexed_size,o.audit_sequence AS committed_size,
           s.published_size AS signature_confirmed_size,
           s.published_size AS witness_read_confirmed_size,
           s.published_size AS archive_read_confirmed_size,
           CASE WHEN e.sequence IS NOT NULL
                THEN GREATEST(0,EXTRACT(epoch FROM statement_timestamp() - e.created_at))
           END AS oldest_unpublished_seconds
    FROM audit_merkle_streams s JOIN organizations o ON o.id = s.tenant_id
    LEFT JOIN audit_events e ON e.tenant_id = s.tenant_id AND e.sequence = s.published_size + 1
    WHERE s.tenant_id = %(tenant)s
"""


def status(conn, tenant: str) -> dict:
    row = conn.execute(CHECKPOINT_STATUS_SQL, {"tenant": tenant}).fetchone()
    if row is None:
        raise ValueError("Organization is not enrolled for audit Merkle checkpoints")
    if row["committed_size"] < row["indexed_size"] or (
        row["committed_size"] > row["published_size"] and row["oldest_unpublished_seconds"] is None
    ):
        raise ValueError("Audit ledger has an unavailable pending prefix")
    row["oldest_unpublished_seconds"] = float(row["oldest_unpublished_seconds"] or 0)
    return row


def proof(
    conn, tenant: str, stream: str, registry: WitnessRegistry, sequence: int, *, from_size: int = 0,
) -> dict:
    current = status(conn, tenant)
    size = current["published_size"]
    if not 1 <= sequence <= size or not 0 <= from_size <= size:
        raise ValueError("Requested sequence or previous size is beyond the published audit tree")
    node = _load_nodes(conn, tenant)
    receipt = _receipt(conn, tenant, size, stream, registry)
    ancestor = _receipt(conn, tenant, from_size, stream, registry)
    return {
        "sequence": sequence,
        "leaf_hash": node(0, sequence - 1).hex(),
        "inclusion": inclusion_path(node, sequence - 1, size),
        "receipt": receipt.model_dump(mode="json"),
        "consistency": consistency_path(node, from_size, size),
        "previous": ancestor.model_dump(mode="json") if ancestor else None,
    }
