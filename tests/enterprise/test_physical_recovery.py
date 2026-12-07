"""Exercise operator-controlled physical PITR on a disposable PostgreSQL cluster."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import shutil
import socket
import subprocess
import time
from uuid import uuid4

import httpx
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from agentbus.enterprise.config import Settings
from agentbus.enterprise.db import SERVICE_ROLE, migrate
from agentbus.enterprise.effects import INVOICE_OPERATION
from agentbus.enterprise.recovery_gate import AUTHORITY_FILE, INCARNATION
from agentbus.repair.integration.testing import _available_loopback_port, _owned_postmaster, disposable_postgres
from test_control_plane import add_agent, add_member, bootstrap, client, create_app, network_app, psycopg, success
from test_external_effects import _form, _policy, business_api  # noqa: F401
from test_recovery_gate import _activate, _heads, _identity, _report_target, _write

OPT_IN = "SYNDRA_TEST_PHYSICAL_RESTORE"
REPORT = "SYNDRA_TEST_PHYSICAL_RESTORE_REPORT"


def _tool(name, *args, environment=None):
    binary = shutil.which(name)
    if binary is None:
        raise RuntimeError(f"Physical recovery requires {name} from the selected PostgreSQL suite")
    # pg_ctl children can keep inherited pipes open on Windows after successful startup.
    result = subprocess.run(
        (binary, *map(str, args)), env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=75, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Disposable physical recovery command {name} failed with {result.returncode}")


def _settings(data, **values):
    with (data / "postgresql.conf").open("a", encoding="utf-8") as config:
        for name, value in values.items():
            literal = value.replace("\\", "\\\\").replace("'", "''")
            config.write(f"\n{name} = '{literal}'\n")


def _copy_command(source, destination):
    # The path is generated under the owned test directory. Quote the PostgreSQL placeholders
    # because they expand into filenames before its archive/restore shell starts.
    return f'copy /Y "{source}" "{destination}"' if os.name == "nt" else f'cp "{source}" "{destination}"'


def _archive_config(archive):
    path = str(archive)
    if re.search(r'[%$"\x27\x60\r\n!]', path):
        raise RuntimeError("Select a fixture temporary directory without shell metacharacters")

    def configure(data):
        _settings(data, archive_mode="on", archive_command=_copy_command("%p", str(archive / "%f")))

    return configure


@contextmanager
def _restore(base, archive, site, target, connection_parameters):
    site.mkdir()
    data = site / "data"
    shutil.copytree(base, data)
    _settings(
        data, archive_mode="off", restore_command=_copy_command(str(archive / "%f"), "%p"),
        recovery_target_name=target, recovery_target_action="promote", recovery_target_timeline="current",
    )
    (data / "recovery.signal").touch()
    port = _available_loopback_port()
    admin = make_conninfo(**{**connection_parameters, "port": port})
    try:
        _tool("pg_ctl", "start", "-D", data, "-l", site / "postgres.log", "-w", "-t", "45", "-o",
              f"-h 127.0.0.1 -p {port} -c unix_socket_directories=")
        assert _owned_postmaster(data, port)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            with psycopg.connect(admin, autocommit=True) as conn:
                ready, timeline = conn.execute(
                    "SELECT NOT pg_is_in_recovery(), "
                    "CASE WHEN NOT pg_is_in_recovery() THEN left(pg_walfile_name(pg_current_wal_lsn()), 8) END"
                ).fetchone()
                if ready:
                    yield admin, timeline
                    return
            time.sleep(0.2)
        raise RuntimeError("The disposable database did not reach the named restore point")
    finally:
        if (data / "postmaster.pid").exists():
            if not _owned_postmaster(data, port):
                raise RuntimeError("Refusing to stop a PostgreSQL process outside the owned restore fixture")
            _tool("pg_ctl", "stop", "-D", data, "-m", "fast", "-w", "-t", "15")


def _point(admin, target):
    with psycopg.connect(admin, autocommit=True) as conn:
        return conn.execute(
            "SELECT pg_walfile_name(pg_create_restore_point(%s))", (target,),
        ).fetchone()[0]


def _wait_archived(admin, archive, segments):
    with psycopg.connect(admin, autocommit=True) as conn:
        expected_bytes = conn.execute("SELECT pg_size_bytes(current_setting('wal_segment_size'))").fetchone()[0]
        conn.execute("SELECT pg_switch_wal()")
    end = time.monotonic() + 30
    while time.monotonic() < end:
        if all(path.is_file() and path.stat().st_size == expected_bytes for path in (archive / name for name in segments)):
            return
        time.sleep(0.2)
    raise RuntimeError("Completed WAL segments were not archived by the disposable source")


def _fresh_authority(identity):
    return {"version": 1, "incarnation": uuid4().hex, "state": "quarantined", **identity}


@pytest.mark.skipif(os.getenv(OPT_IN) != "1", reason="Run the owned native PostgreSQL physical restore fixture")
def test_same_identity_pitr_requires_quarantine_review_and_target_fence(tmp_path, monkeypatch, business_api):
    monkeypatch.setenv("SYNDRA_ENTERPRISE_DB_DURABILITY", "local")
    archive, base = tmp_path / "wal-archive", tmp_path / "base"
    retained = tmp_path / "independent"
    archive.mkdir()
    retained.mkdir()
    authority_path, review_path = retained / "authority.json", retained / "review.json"
    catalog = retained / "connectors.json"
    tenant = "physical-recovery"
    _write(catalog, [{"tenant": tenant, **business_api["entry"]}])
    service_password = token_urlsafe(32)

    def runtime(admin):
        service = make_conninfo(admin, user=SERVICE_ROLE, password=service_password)
        return network_app(create_app(Settings(service, preview=True, effect_connectors=str(catalog))))

    with disposable_postgres(tmp_path, configure=_archive_config(archive)) as (source, source_dir):
        connection_parameters = conninfo_to_dict(source)
        secret = Path(connection_parameters.pop("passfile")).read_text(encoding="utf-8").strip().rsplit(":", 1)[1]
        connection_parameters["password"] = secret
        change = sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}")
        with psycopg.connect(source, autocommit=True, row_factory=dict_row) as admin:
            admin.execute(change.format(sql.Identifier(SERVICE_ROLE), sql.Literal(service_password)))
            version = admin.execute("SHOW server_version").fetchone()["server_version"]
        migrate(source)
        with psycopg.connect(source, autocommit=True, row_factory=dict_row) as admin:
            owner_token = bootstrap(admin, tenant, tenant, "owner", 3600)["credential"]["token"]

        identity = _identity(source)
        initial = _fresh_authority(identity)
        _activate(source, authority_path, review_path, initial, _heads(source))
        monkeypatch.setenv(AUTHORITY_FILE, str(authority_path))
        monkeypatch.setenv(INCARNATION, initial["incarnation"])

        # The base predates approval and both named targets. The restored action requires WAL replay.
        _tool("pg_basebackup", f"--dbname={source}", "--pgdata", base, "--wal-method=stream",
              "--checkpoint=fast", "--no-password", environment={**os.environ, "PGPASSWORD": secret})
        with runtime(source) as original_url, client(original_url, owner_token) as owner:
            reviewer = add_member(owner, "reviewer", "approver")
            security = add_member(owner, "review-security", "security_admin")
            agent, credential = add_agent(owner, INVOICE_OPERATION)
            success(owner.post("/v1/policies", json=_policy()), 201)
            with client(original_url, credential["token"]) as worker:
                action = success(worker.post("/v1/actions/submit", json=_form(agent, "ordinary", "physical-pitr")))
                endpoint = f"/v1/actions/{action['id']}"
                with client(original_url, reviewer) as first, client(original_url, security) as second:
                    success(first.post(endpoint + "/approvals", json={"decision": "approve"}))
                    assert success(second.post(endpoint + "/approvals", json={"decision": "approve"}))["state"] == "READY"
                before = _point(source, "before_invoice_effect")
                assert success(worker.post(endpoint + "/execute"))["verification_state"] == "VERIFIED_SUCCESS"
                receipt = success(owner.get(endpoint + "/receipt"))
                operation_id = receipt["receipt"]["observation"]["operation_id"]
                _report_target(business_api, operation_id)
                success(owner.delete(f"/v1/agents/{agent}/credentials/{credential['id']}"), 204)
                assert worker.get("/v1/me").status_code == 401

            # Protect the authority and receipt outside both the database's base backup and the archive.
            quarantine = _fresh_authority(identity)
            _write(authority_path, quarantine)
            business_api["rotate_writer"]()
            with httpx.Client(base_url=business_api["entry"]["origin"], timeout=3, trust_env=False) as target:
                rejected = target.patch("/v1/invoices/ordinary/status", headers={
                    "Authorization": "Bearer " + business_api["secret_values"][0],
                    "If-Match": '"0"', "Idempotency-Key": operation_id,
                }, json={"status": "approved"})
                assert rejected.status_code == 401
            assert owner.get("/healthz").status_code == 200
            assert owner.get("/v1/me").status_code == 503
            retained_heads = _heads(source)
            _write(retained / "source-review.json", {
                "tenant_heads": retained_heads, "revoked_credential": credential["id"], "receipt": receipt,
            })
            after = _point(source, "after_revocation_and_receipt")
            _wait_archived(source, archive, (before, after))
    # The original postmaster was stopped before any restored API or writer can start.
    assert not (source_dir / "data" / "postmaster.pid").exists()
    with socket.socket() as probe:
        probe.settimeout(1)
        assert probe.connect_ex(("127.0.0.1", int(connection_parameters["port"]))) != 0

    monkeypatch.setenv(INCARNATION, quarantine["incarnation"])
    with _restore(base, archive, tmp_path / "stale", "before_invoice_effect", connection_parameters) as (stale, stale_line):
        assert _identity(stale) == identity
        with psycopg.connect(stale, autocommit=True) as admin:
            assert admin.execute(
                "SELECT state FROM syndra_enterprise.actions WHERE id = %s", (action["id"],)
            ).fetchone() == ("READY",)
            assert admin.execute(
                "SELECT revoked_at FROM syndra_enterprise.credentials WHERE id = %s", (credential["id"],)
            ).fetchone() == (None,)
        with runtime(stale) as url, client(url, credential["token"]) as old_authority:
            assert old_authority.get("/healthz").status_code == 200
            assert old_authority.get("/readyz").status_code == 503
            assert old_authority.get("/v1/me").status_code == 503
            assert old_authority.post(endpoint + "/execute").status_code == 503
            with pytest.raises(ValueError, match="independently retained inventory"):
                _activate(stale, authority_path, review_path, quarantine, retained_heads)
            assert old_authority.post(endpoint + "/execute").status_code == 503
        assert json.loads(authority_path.read_text(encoding="utf-8"))["state"] == "quarantined"
        _report_target(business_api, operation_id)

    with _restore(base, archive, tmp_path / "reviewed", "after_revocation_and_receipt", connection_parameters) as (
        reviewed, reviewed_line,
    ):
        assert _identity(reviewed) == identity and _heads(reviewed) == retained_heads
        _activate(reviewed, authority_path, review_path, quarantine, retained_heads)
        with runtime(reviewed) as url, client(url, owner_token) as owner, client(url, credential["token"]) as revoked:
            assert success(owner.get("/readyz"))["status"] == "ready"
            assert revoked.get("/v1/me").status_code == 401
            assert revoked.post(endpoint + "/execute").status_code == 401
            assert success(owner.get(endpoint + "/receipt")) == receipt
    assert business_api["calls"]["ordinary"] == 1
    _report_target(business_api, operation_id)

    if output := os.getenv(REPORT):
        evidence = {
            "status": "passed",
            "source_commit": subprocess.check_output(("git", "rev-parse", "HEAD"), text=True).strip(),
            "postgresql": version,
            "durability": "local",
            "recovery_profile": "native-single-host-operator-quarantine",
            "configured_database_identity": identity,
            "physical_base_backup": True,
            "stale_restore": {
                "named_wal_target": "before_invoice_effect", "timeline": stale_line, "same_identity": True,
                "stale_ready_approval_and_unrevoked_credential_present": True, "api_and_dispatch_quarantined": True,
                "bind_refused_independent_inventory_mismatch": True,
            },
            "reviewed_restore": {
                "named_wal_target": "after_revocation_and_receipt", "timeline": reviewed_line, "same_identity": True,
                "bind_confirmed_before_activation": True, "credential_remained_revoked": True,
                "receipt_sha256": receipt["sha256"], "target_operation_id": operation_id, "target_write_count": 1,
            },
            "source_postmaster_stopped_before_restore": True,
            "former_writer_credential_rejected_by_target_before_restore": True,
            "independent_review_sha256": sha256((retained / "source-review.json").read_bytes()).hexdigest(),
            "scope": "Disposable same-identity PITR after explicit quarantine and fencing. One host and native PostgreSQL.",
        }
        Path(output).write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
