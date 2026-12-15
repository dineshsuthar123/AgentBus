from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from hashlib import sha256
from importlib.resources import files
from importlib.resources.abc import Traversable
from time import monotonic

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .admission import control_traffic
from .durability import (
    LOCAL,
    SYNCHRONOUS,
    DurabilityUnavailable,
    check_primary,
    configured_durability,
    durable_transaction,
)
from .recovery_gate import RecoveryGate
from .telemetry import measure_phase, profile_enabled, transaction_phases

SCHEMA = "syndra_enterprise"
SERVICE_ROLE = "syndra_enterprise_service"
TENANT_PATTERN = r"[a-z][a-z0-9-]{0,62}"


def _migration_files() -> list[Traversable]:
    return sorted(
        (item for item in files(__package__).joinpath("migrations").iterdir() if item.name.endswith(".sql")),
        key=lambda item: item.name,
    )


def _migration_digest(source: bytes) -> str:
    # Git for Windows may check out SQL with CRLF.
    return sha256(source.replace(b"\r\n", b"\n")).hexdigest()


@cache
def _expected_migrations() -> dict[str, str]:
    return {item.name: _migration_digest(item.read_bytes()) for item in _migration_files()}


@contextmanager
def scoped_transaction(
    connection: psycopg.Connection, tenant_id: str, *, durability: str = LOCAL,
    recovery_gate: RecoveryGate | None = None,
) -> Iterator[psycopg.Connection]:
    if not re.fullmatch(TENANT_PATTERN, tenant_id):
        raise ValueError("Invalid organization identifier")
    with durable_transaction(connection, durability):
        settings = """
            SELECT pg_catalog.set_config('search_path', 'syndra_enterprise, pg_catalog', true),
                   pg_catalog.set_config('statement_timeout', '5s', true),
                   pg_catalog.set_config('lock_timeout', '3s', true),
                   pg_catalog.set_config('syndra.tenant_id', %s, true)
        """
        if recovery_gate is None:
            connection.execute(settings, (tenant_id,))
        else:
            # Check live enrollment on every runtime transaction. An older live
            # checkout can outlast enrollment of the database it is connected to.
            settings += """
                , (SELECT pg_catalog.row_to_json(binding)
                   FROM syndra_enterprise.runtime_recovery_binding() AS binding) AS recovery_binding
            """
            with connection.cursor(row_factory=dict_row) as cursor:
                row = cursor.execute(settings, (tenant_id,)).fetchone()
            recovery_gate.require_binding(row["recovery_binding"])
        yield connection


class Database:
    def __init__(self, dsn: str, *, max_size: int = 12, control_reserve: int = 0):
        if not 0 <= control_reserve < max_size:
            raise ValueError("Invalid control connection reservation")
        self.dsn = dsn
        self.durability = configured_durability()
        self.recovery_gate = RecoveryGate.from_env()
        self.pool = self._new_pool(max_size - control_reserve)
        self.control_pool = self._new_pool(control_reserve) if control_reserve else None

    def _new_pool(self, capacity: int) -> ConnectionPool:
        kwargs = {"row_factory": dict_row, "connect_timeout": 4, "autocommit": True}
        if self.durability == SYNCHRONOUS:
            kwargs["target_session_attrs"] = "read-write"
        return ConnectionPool(
            self.dsn, kwargs=kwargs, min_size=1, max_size=capacity, timeout=4, max_waiting=64, open=False,
        )

    def _request_pool(self) -> ConnectionPool:
        if self.control_pool is not None and control_traffic.get():
            return self.control_pool
        return self.pool

    def open(self) -> None:
        self.pool.open(wait=True, timeout=8)
        if self.control_pool is not None:
            self.control_pool.open(wait=True, timeout=8)

    def close(self) -> None:
        self.pool.close()
        if self.control_pool is not None:
            self.control_pool.close()

    @contextmanager
    def transaction(self, tenant_id: str) -> Iterator[psycopg.Connection]:
        if not profile_enabled:
            with self._request_pool().connection() as connection, self._scoped(connection, tenant_id):
                yield connection
            return
        with ExitStack() as stack:
            lane = "control" if self.control_pool is not None and control_traffic.get() else "execution"
            with measure_phase(f"db.{lane}.connection_acquisition"):
                connection = stack.enter_context(self._request_pool().connection())
            with (
                measure_phase("db.transaction"), transaction_phases() as timings,
                self._scoped(connection, tenant_id),
            ):
                yield connection
                if timings is not None:
                    timings["db.precommit"] = monotonic()

    @contextmanager
    def _scoped(self, connection: psycopg.Connection, tenant_id: str) -> Iterator[psycopg.Connection]:
        try:
            with scoped_transaction(
                connection, tenant_id, durability=self.durability, recovery_gate=self.recovery_gate,
            ):
                yield connection
        except (DurabilityUnavailable, psycopg.errors.ReadOnlySqlTransaction):
            # Exclude an old primary or uncertain connection from the pool. A new
            # connection lets libpq select the current writable member.
            connection.close()
            raise

    def check(self, *, allow_quarantine: bool = False) -> None:
        with self._request_pool().connection() as connection:
            role = connection.execute(
                "SELECT current_user AS name, rolsuper OR rolbypassrls AS bypass "
                "FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            if role["name"] != SERVICE_ROLE or role["bypass"]:
                raise RuntimeError("Enterprise requires the restricted service database role")
            if self.durability == SYNCHRONOUS:
                check_primary(connection)
            connection.execute("SELECT 1 FROM syndra_enterprise.organizations LIMIT 1")
            applied = {
                row["name"]: row["sha256"]
                for row in connection.execute("SELECT name, sha256 FROM syndra_enterprise.schema_migrations")
            }
            if any(applied.get(name) != digest for name, digest in _expected_migrations().items()):
                raise RuntimeError("Enterprise database schema does not match the bundled migrations")
            self.recovery_gate.check(connection, allow_quarantine=allow_quarantine)


def migrate(dsn: str | None = None) -> list[str]:
    dsn = dsn or os.environ["SYNDRA_ENTERPRISE_ADMIN_DSN"]
    applied = []
    with psycopg.connect(dsn, connect_timeout=5) as db:
        db.execute("SET LOCAL statement_timeout = '30s'")
        db.execute("SELECT pg_advisory_xact_lock(718453210029)")
        db.execute("CREATE SCHEMA IF NOT EXISTS syndra_enterprise")
        db.execute("SET LOCAL search_path = syndra_enterprise, pg_catalog")
        db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, sha256 text NOT NULL)")
        for item in _migration_files():
            source = item.read_bytes()
            digest = _migration_digest(source)
            row = db.execute("SELECT sha256 FROM schema_migrations WHERE name = %s", (item.name,)).fetchone()
            if row:
                if row[0] != digest:
                    raise RuntimeError(f"Applied migration changed: {item.name}")
                continue
            db.execute(source.decode("utf-8"))
            db.execute("INSERT INTO schema_migrations VALUES (%s, %s)", (item.name, digest))
            applied.append(item.name)
    return applied
