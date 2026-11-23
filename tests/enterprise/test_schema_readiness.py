from __future__ import annotations

import os
from uuid import uuid4

import pytest

from tests.enterprise.test_control_plane import Settings, create_app, migrate, psycopg

from psycopg import sql
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient


def test_api_requires_all_bundled_migrations_with_matching_checksums():
    admin = os.getenv("SYNDRA_ENTERPRISE_TEST_ADMIN_DSN")
    service = os.getenv("SYNDRA_ENTERPRISE_TEST_DSN")
    if not (admin and service):
        pytest.skip("Provide disposable PostgreSQL admin and restricted-role test DSNs")

    fixture_name = f"readiness_{uuid4().hex}"
    fixture_database = sql.Identifier(fixture_name)
    fixture_admin = make_conninfo(admin, dbname=fixture_name)
    fixture_service = make_conninfo(service, dbname=fixture_name)
    settings = Settings(fixture_service, preview=True)
    with psycopg.connect(admin, autocommit=True) as maintenance:
        maintenance.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(fixture_database))
        try:
            with pytest.raises(psycopg.errors.UndefinedTable, match="syndra_enterprise"):
                with TestClient(create_app(settings)):
                    pytest.fail("API started against an unmigrated database")

            migration = "024_schema_readiness.sql"
            assert migration in migrate(fixture_admin)
            with (
                TestClient(create_app(settings)) as api,
                psycopg.connect(fixture_admin, autocommit=True) as ledger,
                psycopg.connect(fixture_service, autocommit=True) as restricted,
            ):
                assert api.get("/readyz").json() == {"status": "ready"}
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    restricted.execute("DELETE FROM syndra_enterprise.schema_migrations WHERE name = %s", (migration,))
                digest, = ledger.execute(
                    "DELETE FROM syndra_enterprise.schema_migrations WHERE name = %s RETURNING sha256", (migration,),
                ).fetchone()
                assert api.get("/readyz").status_code == 503
                assert api.get("/healthz").json() == {"status": "alive"}
                with pytest.raises(RuntimeError, match="schema does not match"):
                    with TestClient(create_app(settings)):
                        pytest.fail("API started with a missing migration")
                ledger.execute(
                    "INSERT INTO syndra_enterprise.schema_migrations VALUES (%s, %s)", (migration, "0" * 64),
                )
                assert api.get("/readyz").status_code == 503
                with pytest.raises(RuntimeError, match=f"Applied migration changed: {migration}"):
                    migrate(fixture_admin)
                ledger.execute(
                    "UPDATE syndra_enterprise.schema_migrations SET sha256 = %s WHERE name = %s", (digest, migration),
                )
                ledger.execute(
                    "INSERT INTO syndra_enterprise.schema_migrations VALUES (%s, %s)", ("future.sql", "0" * 64),
                )
                assert api.get("/readyz").json() == {"status": "ready"}
                assert migrate(fixture_admin) == []
        finally:
            maintenance.execute(sql.SQL("DROP DATABASE {}").format(fixture_database))
