"""Check actual recovery binding acknowledgement on the owned Patroni fixture."""

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest
from psycopg.conninfo import make_conninfo

from agentbus.enterprise.__main__ import bootstrap
from agentbus.enterprise.config import Settings
from agentbus.enterprise.db import migrate
from agentbus.enterprise.durability import ENVIRONMENT, SYNCHRONOUS
from agentbus.enterprise.recovery_gate import (
    AUTHORITY_FILE, INCARNATION, _audit_heads, _database_identity, bind_reviewed_database,
)
from scripts.enterprise_patroni_acceptance import ROOT, laboratory, wait_for
from test_control_plane import client, network_app, success
from test_patroni_dispatch import withhold_acknowledgement


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def prepare_binding(lab, primary, folder):
    migrate(lab.dsn(node=primary))
    tenant = "binding-lab"
    with lab.connect(node=primary, database="syndra") as db:
        token = bootstrap(db, tenant, "Binding Lab", "owner", 3600)["credential"]["token"]
        heads = _audit_heads(db)
        authority = {
            "version": 1, "incarnation": uuid4().hex, "state": "quarantined", **_database_identity(db),
        }
    review = {
        "version": 1, "incarnation": authority["incarnation"], "tenant_heads": heads,
        "cutover_review_sha256": sha256(b"owned recovery binding review").hexdigest(),
    }
    authority_path, review_path = folder / "authority.json", folder / "retained-review.json"
    write_json(authority_path, authority)
    write_json(review_path, review)
    return authority, authority_path, review, review_path, token


@contextmanager
def bind_process(lab, primary, name, authority_path, review_path, *, source=ROOT, weaker_defaults=True):
    # Exercise selection of the required mode even when this session starts with weaker settings.
    settings = {"options": "-c synchronous_commit=off -c client_min_messages=error"} if weaker_defaults else {}
    dsn = make_conninfo(lab.dsn(node=primary), application_name=name, **settings)
    env = {
        **os.environ, "PYTHONPATH": str(source),
        "SYNDRA_ENTERPRISE_ADMIN_DSN": dsn, ENVIRONMENT: SYNCHRONOUS,
    }
    process = subprocess.Popen(
        (sys.executable, "-m", "agentbus.enterprise.recovery_gate", "bind", "--authority",
         str(authority_path), "--review", str(review_path)),
        cwd=source, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=12)


def binding_wait(lab, primary, name, process):
    def waiting_pid():
        assert process.poll() is None, "The CLI exited before its synchronous commit could be observed"
        with lab.connect(node=primary) as db:
            row = db.execute(
                "SELECT pid FROM pg_stat_activity WHERE datname = 'syndra' AND application_name = %s "
                "AND wait_event = 'SyncRep'", (name,),
            ).fetchone()
        return row["pid"] if row else None

    return wait_for(waiting_pid, "operator bind waiting for standby acknowledgement", seconds=10)


def cancel_wait(lab, primary, name, process):
    pid = binding_wait(lab, primary, name, process)
    with lab.connect(node=primary) as db:
        assert db.execute("SELECT pg_cancel_backend(%s) AS cancelled", (pid,)).fetchone()["cancelled"]
    stdout, stderr = process.communicate(timeout=12)
    return process.returncode, stdout, stderr


def binding_snapshot(lab, node):
    with lab.connect(node=node, database="syndra") as db:
        binding = db.execute(
            "SELECT incarnation, review_digest, xmin::text AS writer_xid "
            "FROM syndra_enterprise.recovery_incarnation"
        ).fetchone()
        heads = _audit_heads(db)
        audit = db.execute(
            "SELECT tenant_id, sequence, target_id, details FROM syndra_enterprise.audit_events "
            "WHERE kind = 'recovery.incarnation_bound' ORDER BY tenant_id, sequence"
        ).fetchall()
    return binding, heads, audit


def test_recovery_bind_requires_top_level_replicated_acknowledgement(tmp_path, monkeypatch):
    if os.getenv("SYNDRA_TEST_PATRONI") != "1":
        pytest.skip("Run the disposable Patroni acceptance entry point for live recovery binding")
    output = Path(os.getenv("SYNDRA_TEST_PATRONI_REPORT", str(tmp_path / "patroni-report.json")))
    output = output.with_name(f"{output.stem}-recovery-binding.json")
    monkeypatch.setenv("SYNDRA_TEST_PATRONI_REPORT", str(output))
    monkeypatch.setenv(ENVIRONMENT, SYNCHRONOUS)
    with laboratory() as lab, lab.capture_failure():
        primary, eligible = lab.wait_synced(all_followers=True)
        authority, authority_path, review, review_path, token = prepare_binding(lab, primary, tmp_path)
        assert (primary, eligible) == lab.wait_synced(expected=primary, all_followers=True)
        review_digest = sha256(review_path.read_bytes()).hexdigest()
        authority_bytes = authority_path.read_bytes()
        expected_binding = {"incarnation": authority["incarnation"], "review_digest": review_digest}
        expected_result = {
            "incarnation": authority["incarnation"], "review_sha256": review_digest, "tenants": 1,
        }
        lab.stage = "reject_nested_bind"
        with lab.connect(node=primary, database="syndra") as db:
            with db.transaction():
                with pytest.raises(ValueError, match="outside a transaction or pipeline"):
                    bind_reviewed_database(db, authority_path, review_path)
            with db.pipeline():
                with pytest.raises(ValueError, match="outside a transaction or pipeline"):
                    bind_reviewed_database(db, authority_path, review_path)
        assert binding_snapshot(lab, primary) == (None, review["tenant_heads"], [])

        lab.stage = "cancel_binding_acknowledgements"
        attempts = []
        with withhold_acknowledgement(lab, primary):
            for suffix in ("initial", "retry"):
                name = f"syndra-recovery-bind-{suffix}"
                with bind_process(lab, primary, name, authority_path, review_path) as process:
                    code, stdout, stderr = cancel_wait(lab, primary, name, process)
                assert code == 2 and not stdout
                assert "Recovery binding commit acknowledgement is unconfirmed" in stderr
                assert authority_path.read_bytes() == authority_bytes
                binding, heads, audit = binding_snapshot(lab, primary)
                assert {key: binding[key] for key in expected_binding} == expected_binding
                assert len(audit) == 1 and audit[0]["details"]["review_sha256"] == review_digest
                attempts.append({
                    "cli_exit": code, "success_document": bool(stdout), "observed_syncrep": True,
                    "local_writer_xid": binding["writer_xid"], "audit_events": len(audit),
                })
        assert attempts[0]["local_writer_xid"] != attempts[1]["local_writer_xid"]
        assert heads["binding-lab"]["sequence"] == review["tenant_heads"]["binding-lab"]["sequence"] + 1

        lab.stage = "confirm_recovery_binding"
        assert (primary, eligible) == lab.wait_synced(expected=primary, all_followers=True)
        name = "syndra-recovery-bind-confirm"
        with ExitStack() as child:
            with withhold_acknowledgement(lab, primary):
                # Start the CLI only after both followers have stopped acknowledging.
                process = child.enter_context(bind_process(lab, primary, name, authority_path, review_path))
                binding_wait(lab, primary, name, process)
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0 and not stderr
            assert json.loads(stdout) == expected_result
        assert authority_path.read_bytes() == authority_bytes
        confirmation = binding_snapshot(lab, primary)
        assert confirmation[0]["writer_xid"] != attempts[1]["local_writer_xid"]
        assert confirmation[1:] == (heads, audit)
        assert lab.election()["sync_standbys"] == [eligible]
        with lab.connect(node=eligible, database="syndra") as standby:
            assert standby.execute("SELECT pg_is_in_recovery() AS recovery").fetchone()["recovery"]
        assert binding_snapshot(lab, eligible) == confirmation

        lab.stage = "reject_changed_review"
        write_json(review_path, {**review, "cutover_review_sha256": "a" * 64})
        with bind_process(lab, primary, "syndra-recovery-bind-mismatch", authority_path, review_path) as process:
            stdout, stderr = process.communicate(timeout=12)
            assert process.returncode == 2 and not stdout and "different binding or review" in stderr
        assert binding_snapshot(lab, primary) == confirmation
        assert authority_path.read_bytes() == authority_bytes

        lab.stage = "runtime_quarantine_and_activation"
        monkeypatch.setenv(AUTHORITY_FILE, str(authority_path))
        monkeypatch.setenv(INCARNATION, authority["incarnation"])
        settings = Settings(lab.dsn(service=True), preview=True)
        with network_app(settings) as url, client(url, token) as owner:
            assert owner.get("/readyz").status_code == 503
            assert owner.get("/v1/me").status_code == 503
            pending = authority_path.with_suffix(".pending")
            write_json(pending, {**authority, "state": "active"})
            pending.replace(authority_path)
            assert success(owner.get("/readyz"))["status"] == "ready"
            assert success(owner.get("/v1/me"))["role"] == "owner"

        write_json(output, {
            "source_commit": subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=ROOT, text=True).strip(),
            "profile": {
                "database_durability": SYNCHRONOUS, "physical_hosts": 1, "postgres_members": 3,
                "dcs_members": 1, "primary": primary, "eligible_standby": eligible,
            },
            "observed": {
                "nested_and_pipeline_bind_rejected": True, "cancelled_attempts": attempts,
                "confirmation": {
                    "cli_exit": 0, "observed_syncrep": True, "successful_review_digest": review_digest,
                    "writer_xid_confirmed_on_standby": confirmation[0]["writer_xid"],
                    "binding_and_audit_match_on_standby": True,
                },
                "binding_audit_events": len(audit), "different_review_rejected": True,
                "operator_authority_unchanged_by_cli": True,
                "runtime_status_before_operator_activation": 503, "runtime_status_after_operator_activation": 200,
            },
        })
