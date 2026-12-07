"""Verify SQL acknowledgement at the external write boundary on owned Patroni nodes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

import pytest

from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.db import Database
from agentbus.enterprise.durability import CommitUnconfirmed, DurabilityUnavailable
from scripts.enterprise_patroni_acceptance import NODES, PROFILE, Laboratory, laboratory, wait_for
from test_external_effects import _prepare, accounts, business_api, tenants  # noqa: F401
from test_control_plane import psycopg, success


@pytest.fixture
def ha(monkeypatch):
    if os.getenv("SYNDRA_TEST_PATRONI") != "1":
        pytest.skip("Run the disposable Patroni acceptance entry point for live HA evidence")
    with laboratory() as lab:
        monkeypatch.setenv("SYNDRA_ENTERPRISE_TEST_ADMIN_DSN", lab.dsn())
        monkeypatch.setenv("SYNDRA_ENTERPRISE_TEST_DSN", lab.dsn(service=True))
        monkeypatch.setenv("SYNDRA_ENTERPRISE_DB_DURABILITY", "remote_apply")
        yield lab


@contextmanager
def withhold_acknowledgement(lab, primary):
    paused = []
    try:
        for node in (node for node in NODES if node != primary):
            lab.fault("pause", node)
            paused.append(node)
        yield
    finally:
        for node in paused:
            lab.fault("unpause", node)


def sync_wait(lab, primary, attempt):
    def check():
        if attempt.done():
            result = attempt.result()
            pytest.fail(f"The dispatch returned {result['state']} / {result['verification_state']} with replication paused")
        with lab.connect(node=primary) as db:
            row = db.execute(
                "SELECT pid FROM pg_stat_activity WHERE application_name='syndra-ha-service' "
                "AND wait_event='SyncRep'"
            ).fetchone()
            return row["pid"] if row else None

    return wait_for(check, "the service's replication acknowledgement wait", seconds=4)


def prepare(accounts, invoice, identity):
    action = accounts.create(invoice, identity)
    accounts.approve(action["id"])
    return _prepare(accounts, action["id"])


def target_operation(business, probe):
    with sqlite3.connect(business["database"]) as db:
        return db.execute(
            "SELECT invoice, expected_revision, status, result, revision FROM operations WHERE operation_id = ?",
            (probe.operation_id,),
        ).fetchone()


def write_report(lab, cases, versions):
    path = Path(os.environ["SYNDRA_TEST_PATRONI_REPORT"])
    source = subprocess.check_output(("git", "rev-parse", "HEAD"), text=True).strip()
    tracked = {}
    runner = PROFILE.parents[2] / "scripts" / "enterprise_patroni_acceptance.py"
    for file in (PROFILE, PROFILE.with_name("Dockerfile"), PROFILE.with_name("patroni.yaml"), runner, Path(__file__)):
        tracked[file.resolve().relative_to(PROFILE.parents[2]).as_posix()] = sha256(
            file.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
    value = {
        "source_commit": source, "configuration_sha256": tracked, "observed": cases, "versions": versions,
        "profile": {
            "physical_hosts": 1, "postgres_members": 3, "dcs_members": 1, "watchdog": "off",
            "synchronous_commit": "remote_apply", "synchronous_mode_strict": True,
            "synchronous_standbys": 1, "ttl_seconds": 20, "loop_wait_seconds": 3,
            "multi_host_libpq_target_session": "read-write",
        },
    }
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def test_patroni_dispatch_acknowledgement_and_failover(ha, request, monkeypatch):
    with ha.capture_failure():
        qualify_dispatch(ha, request, monkeypatch)


def qualify_dispatch(ha: Laboratory, request, monkeypatch):
    account = request.getfixturevalue("accounts")
    business = request.getfixturevalue("business_api")
    principal = account.principal
    primary, eligible = ha.wait_synced()
    versions = {
        "postgres": ha.command("exec", "-T", primary, "postgres", "--version"),
        "patroni": ha.command("exec", "-T", primary, "patroni", "--version"),
        "etcd": ha.command("exec", "-T", "etcd", "etcd", "--version").splitlines()[0],
        "client_psycopg": psycopg.__version__,
        "patroni_image": ha.command(
            "image", "inspect", "syndra-patroni-qualification:pg17.9-patroni4.1.5", "--format", "{{.Id}}", docker=True,
        ),
        "etcd_image": ha.command(
            "image", "inspect", "quay.io/coreos/etcd:v3.6.6", "--format", "{{.Id}}", docker=True,
        ),
    }
    cases = {}
    ha.stage = "commit_settings"
    # A trusted application's transaction may not lower its required replication level
    # or suppress the server warnings used to identify a canceled COMMIT wait.
    for setting in ("SET LOCAL synchronous_commit = 'off'", "SET LOCAL client_min_messages = 'error'"):
        with pytest.raises(DurabilityUnavailable, match="settings changed"):
            with account.app.state.db.transaction(account.tenant) as db:
                db.execute(setting)
    cases["setting_overrides"] = {"rejected": 2}

    ha.stage = "acknowledgement_held"
    ha.wait_synced(expected=primary, all_followers=True)
    blocked = prepare(account, "ordinary", "ack-gate-withheld")
    with ThreadPoolExecutor(max_workers=1) as tasks:
        with withhold_acknowledgement(ha, primary):
            attempt = tasks.submit(account.service.execute_prepared_effect, blocked, principal)
            assert sync_wait(ha, primary, attempt)
            assert business["calls"]["ordinary"] == 0
            assert target_operation(business, blocked) is None
        assert attempt.result(timeout=15)["verification_state"] == "VERIFIED_SUCCESS"
    assert business["calls"]["ordinary"] == 1
    assert target_operation(business, blocked) == ("ordinary", 0, "approved", "applied", 1)
    cases["withheld_application_acknowledgment"] = {"target_calls_while_waiting": 0, "target_calls_after_ack": 1}
    write_report(ha, cases, versions)

    ha.stage = "acknowledgement_cancelled"
    cancelled = prepare(account, "recovery", "ack-wait-user-cancelled")
    with ThreadPoolExecutor(max_workers=1) as tasks:
        with withhold_acknowledgement(ha, primary):
            attempt = tasks.submit(account.service.execute_prepared_effect, cancelled, principal)
            pid = sync_wait(ha, primary, attempt)
            with ha.connect(node=primary) as db:
                assert db.execute("SELECT pg_cancel_backend(%s) AS ok", (pid,)).fetchone()["ok"]
            with pytest.raises(CommitUnconfirmed):
                attempt.result(timeout=7)
            with ha.connect(node=primary, database="syndra") as db:
                marker = db.execute(
                    "SELECT verification_dispatched_at FROM syndra_enterprise.action_reconciliation_outbox "
                    "WHERE tenant_id=%s AND action_id=%s",
                    (account.tenant, cancelled.action_id),
                ).fetchone()
            assert marker["verification_dispatched_at"] is not None
            assert target_operation(business, cancelled) is None
    account.service.execute_prepared_effect(cancelled, principal)
    assert business["calls"]["recovery"] == 0
    cases["replication_wait_cancelled"] = {
        "commit_result": "unconfirmed", "visible_original_marker": True, "target_calls_including_same_operation_retry": 0,
    }
    write_report(ha, cases, versions)

    ha.stage = "kill_precondition"
    primary, eligible = ha.wait_synced(expected=primary, all_followers=True)
    interrupted = prepare(account, "lost", "healthy-ack-then-primary-loss")
    ready_to_observe = threading.Event()
    resume_observation = threading.Event()
    actual_observe = account.service._observe_prepared_effect

    def wait_before_observation(probe, **kwargs):
        ready_to_observe.set()
        assert resume_observation.wait(timeout=180)
        return actual_observe(probe, **kwargs)

    started = time.monotonic()
    with monkeypatch.context() as hooks, ThreadPoolExecutor(max_workers=1) as tasks:
        hooks.setattr(account.service, "_observe_prepared_effect", wait_before_observation)
        attempt = tasks.submit(account.service.execute_prepared_effect, interrupted, principal)
        try:
            assert ready_to_observe.wait(timeout=12)
            assert target_operation(business, interrupted) == ("lost", 0, "approved", "applied", 1)
            assert (primary, eligible) == ha.wait_synced(expected=primary, all_followers=True, seconds=12)
            ha.stage = "kill_promotion"
            ha.fault("kill", primary)
            successor = ha.wait_primary(eligible)
            assert successor == eligible
            ha.stage = "kill_replication_reattachment"
            ha.wait_synced(expected=successor)
        finally:
            resume_observation.set()
        try:
            outcome = attempt.result(timeout=15)
        except psycopg.Error:
            outcome = None

    ha.stage = "independent_receipt"
    if outcome is None or outcome["verification_state"] != "VERIFIED_SUCCESS":
        # The old backend can disappear and its observer lease can expire.
        # The successor waits for the durable claim to become eligible.
        def observe_without_replay():
            try:
                account.service.reconcile_due(account.tenant)
                state = success(account.owner.get(f"/v1/actions/{interrupted.action_id}"))
                return state if state["verification_state"] == "VERIFIED_SUCCESS" else None
            except psycopg.OperationalError:
                return None

        outcome = wait_for(observe_without_replay, "the successor's independently observed invoice outcome", seconds=35)
    assert outcome["verification_state"] == "VERIFIED_SUCCESS"
    assert business["calls"]["lost"] == 1
    receipt = success(account.owner.get(f"/v1/actions/{interrupted.action_id}/receipt"))
    assert receipt["sha256"] == digest_json(receipt["receipt"])
    assert receipt["receipt"]["observation"]["operation_id"] == interrupted.operation_id
    cases["primary_loss_after_ack_and_target_response_loss"] = {
        "promoted_eligible_member": successor == eligible, "target_calls": 1, "independent_receipt": True,
        "elapsed_seconds_including_observation": round(time.monotonic() - started, 3),
    }
    write_report(ha, cases, versions)

    ha.stage = "former_primary_rejoin"
    ha.command("start", primary)
    ha.refresh_ports(primary)
    wait_for(lambda: ha.role(primary) == "replica", "the old member to rejoin as a replica", seconds=100)
    former, eligible = ha.wait_synced(expected=successor, all_followers=True)
    stranded = prepare(account, "partial", "reachable-former-primary")
    assert (former, eligible) == ha.wait_synced(expected=former, all_followers=True, seconds=12)
    ha.stage = "dcs_partition_promotion"
    with ha.connect(node=former) as before:
        assert before.execute("SELECT NOT pg_is_in_recovery() AS writer").fetchone()["writer"]
        ha.fault("isolate-dcs", former)
        assert before.execute("SELECT 1 AS client_reachable").fetchone()["client_reachable"] == 1
    start_partition = time.monotonic()
    replacement = ha.wait_primary(eligible)
    assert replacement == eligible
    assert replacement != former
    ha.stage = "dcs_partition_replication_reattachment"
    ha.wait_synced(expected=replacement)
    assert ha.direct_read_only(former)
    stale = Database(ha.dsn(service=True, node=former), max_size=1)
    try:
        from psycopg_pool import PoolTimeout

        with pytest.raises((psycopg.OperationalError, PoolTimeout)):
            stale.open()
            with stale.transaction(account.tenant):
                pytest.fail("The former primary became a usable writer after losing its DCS lease")
    finally:
        stale.close()
    assert target_operation(business, stranded) is None and business["calls"]["partial"] == 0
    cases["dcs_isolated_application_reachable_former_primary"] = {
        "client_socket_remained_usable_at_isolation": True, "former_primary_write_rejected_after_promotion": True,
        "target_calls": 0, "elapsed_seconds_until_promoted_and_write_rejected": round(time.monotonic() - start_partition, 3),
    }
    write_report(ha, cases, versions)
