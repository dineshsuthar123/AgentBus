"""Bind restored authority to a separate operator-controlled cutover record."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

import psycopg
from psycopg.pq import PipelineStatus, TransactionStatus
from psycopg.rows import dict_row

from .durability import (
    LOCAL, CommitUnconfirmed, DurabilityUnavailable, configured_durability, durable_transaction,
)

AUTHORITY_FILE = "SYNDRA_ENTERPRISE_RECOVERY_AUTHORITY_FILE"
INCARNATION = "SYNDRA_ENTERPRISE_DEPLOYMENT_INCARNATION"
NONCE = re.compile(r"[0-9a-f]{32}")
AUDIT_DIGEST = re.compile(r"[0-9a-f]{64}")
TENANT = re.compile(r"[a-z][a-z0-9-]{0,62}")
SYSTEM_ID = re.compile(r"[1-9][0-9]{0,18}")


class RecoveryBlocked(psycopg.OperationalError):
    """The running process lacks authority for this database incarnation."""


def _object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Recovery records cannot contain duplicate keys")
    return result


def _read_record(path: Path, *, limit: int) -> tuple[dict, str]:
    # Follow the configured path on every read. Operators publish updates by atomic replacement.
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError("Recovery record exceeds its size limit")
    value = json.loads(content, object_pairs_hook=_object)
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise ValueError("Invalid recovery record version")
    return value, sha256(content).hexdigest()


def _matches(value: object, pattern: re.Pattern) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


@dataclass(frozen=True)
class DeploymentAuthority:
    incarnation: str
    state: str
    system_identifier: str
    database_oid: int

    @classmethod
    def read(cls, path: Path) -> DeploymentAuthority:
        value, _ = _read_record(path, limit=2048)
        if (set(value) != {"version", "incarnation", "state", "system_identifier", "database_oid"}
                or not _matches(value["incarnation"], NONCE)
                or value["state"] not in ("active", "quarantined")
                or not _matches(value["system_identifier"], SYSTEM_ID)
                or type(value["database_oid"]) is not int or not 0 < value["database_oid"] < 2**32):
            raise ValueError("Invalid deployment authority record")
        return cls(value["incarnation"], value["state"], value["system_identifier"], value["database_oid"])


class RecoveryGate:
    def __init__(self, path: Path | None, incarnation: str | None):
        self.path = path
        self.incarnation = incarnation

    @classmethod
    def from_env(cls) -> RecoveryGate:
        path, incarnation = os.getenv(AUTHORITY_FILE), os.getenv(INCARNATION)
        if path is None and incarnation is None:
            return cls(None, None)
        if not path or not Path(path).is_absolute() or not _matches(incarnation, NONCE):
            raise ValueError("Recovery requires an absolute authority path and a valid deployment incarnation")
        return cls(Path(path), incarnation)

    @staticmethod
    def _database_binding(connection) -> dict | None:
        return connection.execute("SELECT * FROM syndra_enterprise.runtime_recovery_binding()").fetchone()

    def require_binding(self, binding: dict | None) -> None:
        if binding is None and self.path is None:
            return
        if binding is None or self.path is None:
            raise RecoveryBlocked("Deployment recovery is quarantined")
        try:
            authority = DeploymentAuthority.read(self.path)
        except (OSError, ValueError, RecursionError) as error:
            raise RecoveryBlocked("Deployment recovery is quarantined") from error
        if (not binding["current_database_matches"] or authority.state != "active"
                or self.incarnation != authority.incarnation
                or binding["incarnation"] != authority.incarnation
                or binding["system_identifier"] != authority.system_identifier
                or binding["database_oid"] != authority.database_oid):
            raise RecoveryBlocked("Deployment recovery is quarantined")

    def check(self, connection, *, allow_quarantine: bool = False) -> None:
        binding = self._database_binding(connection)
        try:
            self.require_binding(binding)
        except RecoveryBlocked:
            if not allow_quarantine:
                raise


def _database_identity(conn) -> dict:
    return conn.execute(
        """
        SELECT system_identifier::text AS system_identifier,
               (SELECT oid FROM pg_catalog.pg_database WHERE datname = pg_catalog.current_database()) AS database_oid
        FROM pg_catalog.pg_control_system()
        """
    ).fetchone()


def _audit_heads(conn) -> dict:
    return {
        row["id"]: {"sequence": row["audit_sequence"], "digest": row["audit_digest"]}
        for row in conn.execute(
            "SELECT id,audit_sequence,audit_digest FROM syndra_enterprise.organizations ORDER BY id"
        )
    }


def _review(path: Path) -> tuple[dict, str]:
    value, digest = _read_record(path, limit=1024 * 1024)
    if (set(value) != {"version", "incarnation", "tenant_heads", "cutover_review_sha256"}
            or not _matches(value["incarnation"], NONCE)
            or not _matches(value["cutover_review_sha256"], AUDIT_DIGEST)
            or not isinstance(value["tenant_heads"], dict)):
        raise ValueError("Invalid reviewed recovery inventory")
    for tenant, head in value["tenant_heads"].items():
        if (not _matches(tenant, TENANT) or not isinstance(head, dict) or set(head) != {"sequence", "digest"}
                or type(head["sequence"]) is not int or not 0 <= head["sequence"] < 2**63
                or not (_matches(head["digest"], AUDIT_DIGEST) if head["sequence"] else head["digest"] == "")):
            raise ValueError("Invalid tenant audit head in recovery inventory")
    return value, digest


def bind_reviewed_database(conn: psycopg.Connection, authority_path: Path, review_path: Path) -> dict:
    """Bind a reviewed cutover on a dedicated, idle management connection."""
    from .audit import append_event

    authority = DeploymentAuthority.read(authority_path)
    review, digest = _review(review_path)
    if authority.state != "quarantined" or authority.incarnation != review["incarnation"]:
        raise ValueError("Publish the reviewed quarantined incarnation before binding")
    mode = configured_durability()
    if (conn.info.transaction_status != TransactionStatus.IDLE
            or conn.info.pipeline_status != PipelineStatus.OFF):
        raise ValueError("Recovery binding requires an idle connection outside a transaction or pipeline")
    ready_to_commit = False
    try:
        with durable_transaction(conn, mode):
            if mode == LOCAL:
                conn.execute("SET LOCAL synchronous_commit = 'local'")
            conn.execute("SET LOCAL search_path = syndra_enterprise, pg_catalog")
            conn.execute("SET LOCAL row_security = off")
            conn.execute("SET LOCAL lock_timeout = '3s'")
            conn.execute("SET LOCAL statement_timeout = '30s'")
            conn.execute("LOCK TABLE recovery_incarnation, organizations IN SHARE ROW EXCLUSIVE MODE")
            identity = _database_identity(conn)
            if identity != {"system_identifier": authority.system_identifier, "database_oid": authority.database_oid}:
                raise ValueError("Quarantine authority is bound to a different database")
            previous = conn.execute(
                "SELECT incarnation, system_identifier::text AS system_identifier, database_oid::bigint AS database_oid, review_digest "
                "FROM recovery_incarnation"
            ).fetchone()
            if previous is not None and previous["incarnation"] == authority.incarnation:
                if previous != {**identity, "incarnation": authority.incarnation, "review_digest": digest}:
                    raise ValueError("This incarnation already has a different binding or review")
            else:
                observed = _audit_heads(conn)
                if observed != review["tenant_heads"]:
                    raise ValueError("Database audit heads differ from the independently retained inventory")
                for tenant in observed:
                    conn.execute("SELECT pg_catalog.set_config('syndra.tenant_id', %s, true)", (tenant,))
                    append_event(conn, tenant, "recovery-operator", "recovery.incarnation_bound", authority.incarnation, {
                        "review_sha256": digest, "cutover_review_sha256": review["cutover_review_sha256"],
                    })
            # An identical retry emits WAL so a synchronous commit confirms replay
            # through the retained binding.
            written = conn.execute(
                """
                INSERT INTO recovery_incarnation (incarnation, system_identifier, database_oid, review_digest)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (singleton) DO UPDATE SET incarnation = EXCLUDED.incarnation,
                    system_identifier = EXCLUDED.system_identifier, database_oid = EXCLUDED.database_oid,
                    review_digest = EXCLUDED.review_digest
                """,
                (authority.incarnation, authority.system_identifier, authority.database_oid, digest),
            )
            if written.rowcount != 1:
                raise ValueError("The recovery binding write did not update the reviewed row")
            if DeploymentAuthority.read(authority_path) != authority:
                raise ValueError("Quarantine authority changed while binding")
            ready_to_commit = True
    except DurabilityUnavailable:
        raise
    except psycopg.Error as error:
        if ready_to_commit:
            raise CommitUnconfirmed("Recovery binding commit acknowledgement is unconfirmed") from error
        raise
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise CommitUnconfirmed("Recovery binding commit acknowledgement is unconfirmed")
    return {"incarnation": authority.incarnation, "review_sha256": digest, "tenants": len(review["tenant_heads"])}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inspect", help="Read the database identity and tenant audit heads as an operator")
    bind = commands.add_parser("bind", help="Verify the independent review and bind the quarantined database")
    bind.add_argument("--authority", type=Path, required=True)
    bind.add_argument("--review", type=Path, required=True)
    args = parser.parse_args()
    try:
        with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_ADMIN_DSN"], row_factory=dict_row,
                             autocommit=True, connect_timeout=5) as conn:
            if args.command == "inspect":
                with conn.transaction():
                    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    conn.execute("SET LOCAL row_security = off")
                    value = {"database": _database_identity(conn), "tenant_heads": _audit_heads(conn)}
            else:
                value = bind_reviewed_database(conn, args.authority, args.review)
    except CommitUnconfirmed:
        parser.error(
            "Recovery binding commit acknowledgement is unconfirmed. Keep authority quarantined and retry the same review."
        )
    except DurabilityUnavailable:
        parser.error("The selected recovery binding durability is unavailable. Keep authority quarantined.")
    except (KeyError, OSError, psycopg.Error):
        parser.error("The operator connection or recovery record is unavailable")
    except (ValueError, RecursionError) as exc:
        parser.error(str(exc) if type(exc) is ValueError else "Invalid recovery record")
    print(json.dumps(value, sort_keys=True))


if __name__ == "__main__":
    main()
