"""Check a wheel-installed Enterprise deployment against an owned PostgreSQL process."""
from __future__ import annotations

import json
from pathlib import Path
from secrets import token_urlsafe
import sys

import psycopg
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

import agentbus
from agentbus.enterprise.__main__ import bootstrap
from agentbus.enterprise.app import create_app
from agentbus.enterprise.config import Settings
from agentbus.enterprise.db import migrate
from agentbus.repair.integration.testing import disposable_postgres


def exercise(fixture_directory: Path) -> dict:
    if not Path(agentbus.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("The enterprise smoke must use the installed wheel")
    with disposable_postgres(fixture_directory) as (admin, _):
        params = conninfo_to_dict(admin)
        params.pop("passfile")
        password = token_urlsafe(32)
        with psycopg.connect(admin) as conn:
            conn.execute(
                psycopg.sql.SQL("CREATE ROLE syndra_enterprise_service LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
                    psycopg.sql.Literal(password)
                )
            )
        service = make_conninfo(**{
            **params, "user": "syndra_enterprise_service", "password": password,
        })
        applied = migrate(admin)
        if not applied or migrate(admin):
            raise RuntimeError("Packaged migrations did not apply exactly once")
        with psycopg.connect(admin, row_factory=dict_row, autocommit=True) as conn:
            tenant = "installed-fixture"
            grants = bootstrap(conn, tenant, "Installed fixture", "installed-owner", 120)
        authorization = {"Authorization": "Bearer " + grants["credential"]["token"]}
        with TestClient(create_app(Settings(service, preview=True))) as api:
            assert api.get("/readyz").status_code == 200
            assert api.get("/v1/me").status_code == 401
            principal = api.get("/v1/me", headers=authorization).raise_for_status().json()
            assert principal["tenant_id"] == tenant and principal["role"] == "owner"
            evidence = api.get("/v1/audit/export", headers=authorization).raise_for_status().json()
            assert evidence["integrity_valid"] is True
            assert [event["kind"] for event in evidence["events"]] == [
                "organization.bootstrapped", "credential.preview_issued",
            ]
        return {
            "status": "PASS", "package_version": agentbus.__version__, "migrations_applied": applied,
            "restricted_database_role": True, "anonymous_access_denied": True,
            "authenticated_tenant": True, "audit_export_integrity": True,
        }


if __name__ == "__main__":
    print(json.dumps(exercise(Path.cwd()), sort_keys=True))
