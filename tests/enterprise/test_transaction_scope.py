"""Check batched transaction scope against the real restricted PostgreSQL role."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from test_control_plane import psycopg, tenants  # noqa: F401

from agentbus.enterprise.db import Database, scoped_transaction


def settings_on(connection):
    return connection.execute(
        """
        SELECT current_setting('search_path') AS search_path,
               current_setting('statement_timeout') AS statement_timeout,
               current_setting('lock_timeout') AS lock_timeout,
               nullif(current_setting('syndra.tenant_id', true), '') AS tenant
        """,
    ).fetchone()


def organizations(connection):
    return [item["id"] for item in connection.execute("SELECT id FROM syndra_enterprise.organizations")]


def test_scope_is_local_to_a_pooled_transaction_and_savepoint(tenants):
    (alpha, beta), settings = tenants
    first, second = alpha["tenant_id"], beta["tenant_id"]
    db = Database(settings.dsn, max_size=1)
    db.open()
    try:
        with db.pool.connection() as connection:
            original = settings_on(connection)
            assert original["tenant"] is None
            assert organizations(connection) == []
            with scoped_transaction(connection, first):
                assert settings_on(connection) == {
                    "search_path": "syndra_enterprise, pg_catalog",
                    "statement_timeout": "5s",
                    "lock_timeout": "3s",
                    "tenant": first,
                }
                assert organizations(connection) == [first]
                with pytest.raises(RuntimeError, match="savepoint"):
                    with scoped_transaction(connection, second):
                        assert organizations(connection) == [second]
                        raise RuntimeError("rollback to the previous savepoint")
                assert organizations(connection) == [first]
            assert settings_on(connection) == original
            assert organizations(connection) == []

        with pytest.raises(RuntimeError, match="outer transaction"):
            with db.transaction(second) as connection:
                assert organizations(connection) == [second]
                raise RuntimeError("rollback the outer transaction")

        with db.pool.connection() as connection:
            assert settings_on(connection) == original
            assert organizations(connection) == []
    finally:
        db.close()


def test_statement_deadline_and_lock_timeout_remain_enforced(tenants):
    (alpha, _), settings = tenants
    tenant = alpha["tenant_id"]
    db = Database(settings.dsn, max_size=3)
    db.open()

    def block_on_lock():
        with pytest.raises(psycopg.errors.LockNotAvailable):
            with db.transaction(tenant) as connection:
                connection.execute("SELECT id FROM organizations FOR UPDATE").fetchone()

    def exceed_statement_deadline():
        with pytest.raises(psycopg.errors.QueryCanceled):
            with db.transaction(tenant) as connection:
                connection.execute("SELECT pg_sleep(6)")

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            statement = executor.submit(exceed_statement_deadline)
            with db.transaction(tenant) as holding:
                holding.execute("SELECT id FROM organizations FOR UPDATE").fetchone()
                lock = executor.submit(block_on_lock)
                lock.result(timeout=10)
            statement.result(timeout=10)
        with db.transaction(tenant) as connection:
            assert organizations(connection) == [tenant]
    finally:
        db.close()
