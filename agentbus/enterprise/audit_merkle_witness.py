"""Monotone v2 checkpoints in the independent witness ledger."""

from __future__ import annotations

import base64
from datetime import datetime, timezone

from .audit_merkle import (
    AuditTreeProposal,
    AuditTreeReceipt,
    proposal_extends,
    receipt_head,
    signature_message,
    verify_tree_signature,
)
from .audit_witness import WitnessLedger, _ledger


class AuditTreeWitness:
    def __init__(self, ledger: WitnessLedger):
        self.ledger = ledger
        self.selected = ledger.selected

    def _open(self, conn) -> None:
        self.ledger._bind_keys(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS merkle_checkpoints (
                tenant_id TEXT NOT NULL,
                stream_id TEXT NOT NULL,
                tree_size INTEGER NOT NULL,
                receipt TEXT NOT NULL,
                PRIMARY KEY (tenant_id,stream_id,tree_size)
            )
            """
        )

    def _read(self, conn, size: int | None) -> AuditTreeReceipt | None:
        tenant, stream = self.selected.tenant_id, self.selected.stream
        sql = "SELECT tree_size,receipt FROM merkle_checkpoints WHERE tenant_id = ? AND stream_id = ?"
        params = (tenant, stream)
        if size is not None:
            sql += " AND tree_size = ?"
            params += (size,)
        row = conn.execute(sql + " ORDER BY tree_size DESC LIMIT 1", params).fetchone()
        if row is None:
            return None
        receipt = AuditTreeReceipt.model_validate_json(row[1])
        key = self.ledger._ledger_keys[tenant].get(receipt.witness_id)
        if (receipt.tenant_id, receipt.witness_stream, receipt.tree_size) != (tenant, stream, row[0]) or (
            key is None or not verify_tree_signature(receipt, key)
        ):
            raise ValueError("Stored audit tree receipt failed verification")
        return receipt

    def checkpoint(self, size: int | None = None) -> AuditTreeReceipt | None:
        with _ledger(self.ledger.database) as conn:
            self._open(conn)
            return self._read(conn, size)

    def append(self, proposal: AuditTreeProposal) -> AuditTreeReceipt:
        head = proposal.head
        if (head.tenant_id, head.witness_stream) != (self.selected.tenant_id, self.selected.stream):
            raise ValueError("Checkpoint belongs to a different tenant or witness stream")
        with _ledger(self.ledger.database) as conn:
            self._open(conn)
            existing = self._read(conn, head.tree_size)
            if existing is not None:
                if receipt_head(existing) != head:
                    raise ValueError("Witness refused divergent history at a signed size")
                return existing
            previous = self._read(conn, None)
            if not proposal_extends(proposal, previous):
                raise ValueError("Checkpoint fails inclusion or append-only verification")
            unsigned = {
                **head.model_dump(mode="json"),
                "witness_id": self.selected.witness_id,
                "signed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            signature = base64.b64encode(self.ledger.key.sign(signature_message(unsigned))).decode("ascii")
            receipt = AuditTreeReceipt.model_validate({**unsigned, "signature": signature})
            conn.execute("INSERT INTO merkle_checkpoints VALUES (?,?,?,?)", (
                head.tenant_id, head.witness_stream, head.tree_size, receipt.model_dump_json(),
            ))
            return receipt
