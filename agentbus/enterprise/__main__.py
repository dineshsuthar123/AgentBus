from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from .audit import append_event, lock_organization
from .auth import IDENTIFIER_PATTERN, new_credential
from .billing import PLAN_LIMITS, STATES, configure_subscription
from .db import TENANT_PATTERN, migrate, scoped_transaction


def _tenant(value: str) -> str:
    if not re.fullmatch(TENANT_PATTERN, value):
        raise argparse.ArgumentTypeError("Use a lowercase organization slug")
    return value


def _identifier(value: str) -> str:
    if not re.fullmatch(IDENTIFIER_PATTERN, value):
        raise argparse.ArgumentTypeError("Use a valid principal identifier")
    return value


def bootstrap(conn, tenant_id: str, name: str, principal_id: str, ttl: int | None) -> dict:
    with scoped_transaction(conn, tenant_id):
        conn.execute("INSERT INTO organizations (id,name) VALUES (%s,%s) ON CONFLICT DO NOTHING", (tenant_id, name))
        lock_organization(conn, tenant_id)
        owner = conn.execute("SELECT role,enabled FROM principals WHERE tenant_id = %s AND id = %s", (tenant_id, principal_id)).fetchone()
        if owner is None:
            if conn.execute("SELECT 1 FROM principals WHERE tenant_id = %s AND role = 'owner'", (tenant_id,)).fetchone():
                raise ValueError("Use the existing bootstrap owner")
            conn.execute(
                "INSERT INTO principals (tenant_id,id,role) VALUES (%s,%s,'owner')",
                (tenant_id, principal_id),
            )
            append_event(conn, tenant_id, principal_id, "organization.bootstrapped", tenant_id, {})
        elif owner["role"] != "owner" or not owner["enabled"]:
            raise ValueError("Bootstrap principal must be an enabled owner")
        result = {"tenant_id": tenant_id, "principal_id": principal_id}
        if ttl is not None:
            credential = new_credential(conn, tenant_id, principal_id, None, ttl)
            append_event(conn, tenant_id, principal_id, "credential.preview_issued", credential["id"], {})
            result["credential"] = credential
        return result


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m agentbus.enterprise")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    seed = commands.add_parser("bootstrap")
    seed.add_argument("--tenant", required=True, type=_tenant)
    seed.add_argument("--name", required=True)
    seed.add_argument("--principal", required=True, type=_identifier)
    seed.add_argument("--ttl-seconds", default=3600, type=int)
    seed.add_argument("--without-token", action="store_true")
    bind = commands.add_parser("bind-oidc")
    bind.add_argument("--tenant", required=True, type=_tenant)
    bind.add_argument("--principal", required=True, type=_identifier)
    bind.add_argument("--issuer", required=True)
    bind.add_argument("--subject", required=True)
    billing = commands.add_parser("configure-subscription")
    billing.add_argument("--tenant", required=True, type=_tenant)
    billing.add_argument("--plan", required=True, choices=PLAN_LIMITS)
    billing.add_argument("--state", required=True, choices=STATES)
    billing.add_argument("--expires-at", type=datetime.fromisoformat)
    openapi = commands.add_parser("export-openapi")
    openapi.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "migrate":
        print(json.dumps({"applied": migrate()}))
        return
    if args.command == "export-openapi":
        from pathlib import Path
        from .app import create_app
        from .config import Settings

        schema = create_app(Settings(
            "unused", preview=True, a2a_public_endpoint="http://127.0.0.1:8080/v1/a2a"
        )).openapi()
        Path(args.output).write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return
    if args.command == "bootstrap":
        if not args.without_token and os.getenv("SYNDRA_ENTERPRISE_PREVIEW") != "1":
            parser.error("Preview credentials require SYNDRA_ENTERPRISE_PREVIEW=1")
        if not 60 <= args.ttl_seconds <= 3600 or not 1 <= len(args.name.strip()) <= 160:
            parser.error("Provide a valid name and lifetime from 60 to 3600 seconds")
    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_ADMIN_DSN"], row_factory=dict_row, autocommit=True) as conn:
        if args.command == "bootstrap":
            ttl = None if args.without_token else args.ttl_seconds
            result = bootstrap(conn, args.tenant, args.name.strip(), args.principal, ttl)
        elif args.command == "configure-subscription":
            with scoped_transaction(conn, args.tenant):
                try:
                    result = configure_subscription(conn, args.tenant, args.plan, args.state, args.expires_at)
                except ValueError as error:
                    parser.error(str(error))
        else:
            with scoped_transaction(conn, args.tenant):
                lock_organization(conn, args.tenant)
                row = conn.execute(
                    "UPDATE principals SET issuer = %s,subject = %s WHERE tenant_id = %s AND id = %s AND role <> 'service_agent' RETURNING id",
                    (args.issuer, args.subject, args.tenant, args.principal),
                ).fetchone()
                if row is None:
                    parser.error("Human principal not found")
                append_event(conn, args.tenant, "bootstrap", "identity.oidc_bound", args.principal, {})
            result = {"tenant_id": args.tenant, "principal_id": args.principal, "bound": True}
    print(json.dumps(result, default=str))


if __name__ == "__main__":
    main()
