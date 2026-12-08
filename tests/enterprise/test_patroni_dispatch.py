"""Verify SQL acknowledgement at the external write boundary on owned Patroni nodes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

import pytest
from psycopg_pool import PoolTimeout

from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.db import Database
from agentbus.enterprise.durability import CommitUnconfirmed, DurabilityUnavailable
from agentbus.enterprise.runtime.models import digest
from agentbus.enterprise.runtime.store import RuntimeStore
from agentbus.enterprise.runtime.worker import work_once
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


def sync_wait(lab, primary, attempt, *, backend_pid=None):
    def check():
        if attempt.done():
            result = attempt.result()
            pytest.fail(f"The dispatch returned {result['state']} / {result['verification_state']} with replication paused")
        with lab.connect(node=primary) as db:
            row = db.execute(
                "SELECT pid FROM pg_stat_activity WHERE application_name='syndra-ha-service' "
                "AND wait_event='SyncRep' AND (%s::int IS NULL OR pid=%s)",
                (backend_pid, backend_pid),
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
    cases["dcs_isolated_application_reachable_former_primary"] = qualify_primary_transition(
        ha, account, business, former, eligible, monkeypatch,
    )
    write_report(ha, cases, versions)


def prepare_transition_workflow(account):
    document = {"check": "independently observed invoice after promotion"}
    definition = success(account.owner.put("/v1/runtime/workflow-definitions/primary-transition", json={
        "expected_revision": 0, "name": "Invoice across primary transition",
        "steps": [
            {"id": "write", "kind": "action.connector.execute.v1", "approval_role": "approver", "max_attempts": 1},
            {"id": "review", "kind": "digest.verify.v1", "depends_on": ["write"], "max_attempts": 1,
             "payload": {"document": document, "expected_sha256": digest(document)}},
        ],
    }), 201)
    action = account.create("transition-allowed", "lease-holder-write")
    account.approve(action["id"])
    run = success(account.workload.post("/v1/runtime/workflow-runs", json={
        "definition_id": "primary-transition", "revision": definition["revision"], "idempotency_key": "transition-run",
        "attempt_budget": 2, "action_bindings": {
            "write": {"action_id": action["id"], "fingerprint": action["fingerprint"]},
        },
    }), 202)
    step = next(item for item in run["steps"] if item["workflow_step"] == "write")
    path = f"/v1/runtime/workflow-runs/{run['id']}"
    success(account.reviewer.post(path + "/steps/write/approval", json={
        "fingerprint": step["approval_fingerprint"], "decision": "approve",
    }))
    return path, step["id"]


def transition_outbox(lab, node, probe):
    with lab.connect(node=node, database="syndra") as conn:
        return conn.execute(
            """
            SELECT i.operation_id, o.verification_dispatched_at IS NOT NULL AS dispatch_marked,
                   o.verification_fence, o.processed_at IS NOT NULL AS processed
            FROM syndra_enterprise.verified_effect_intents i
            JOIN syndra_enterprise.action_reconciliation_outbox o USING (tenant_id, action_id)
            WHERE i.tenant_id = %s AND i.action_id = %s
            """,
            (probe.tenant_id, probe.action_id),
        ).fetchone()


def qualify_primary_transition(ha: Laboratory, account, business, former, eligible, monkeypatch):
    with sqlite3.connect(business["database"]) as target:
        target.executemany("INSERT INTO invoices VALUES (?, 0, 'draft')", [
            ("transition-allowed",), ("transition-unconfirmed",), ("transition-stale",),
        ])
    workflow_path, job_id = prepare_transition_workflow(account)
    with ExitStack() as scope:
        def open_runtime(node=None):
            database = Database(ha.dsn(service=True, node=node), max_size=1)
            scope.callback(database.close)
            database.open()
            with database.transaction(account.tenant) as connection:
                backend_pid = connection.info.backend_pid
            return database, ActionService(database, effect_connectors=account.service.effect_connectors), backend_pid

        original, original_actions, session_pid = open_runtime(former)
        _, unconfirmed_actions, unconfirmed_pid = open_runtime(former)
        runtime = RuntimeStore(original)
        principal = account.principal
        claim = runtime.claim(account.tenant, "transition-old-worker", 12, pool="verified-effects")
        assert claim is not None and claim.job_id == job_id
        allowed, workflow_principal = runtime.prepare_verified_job(claim, original_actions)
        unconfirmed = prepare(account, "transition-unconfirmed", "during-isolation-unconfirmed")
        stale = prepare(account, "transition-stale", "usable-permit-before-isolation")
        assert (former, eligible) == ha.wait_synced(expected=former, all_followers=True, seconds=12)
        leader_before = ha.observe_election()
        assert leader_before["leader"] == former and leader_before["leader_lease"]

        reached_target, abandon_observation = threading.Event(), threading.Event()
        with monkeypatch.context() as hooks, ThreadPoolExecutor(max_workers=2) as tasks:
            # Keep the permitted write's result unknown to the operator after it reaches the target.
            # The successor must independently observe it rather than using this sender's response.
            def interrupted_observation(probe, **_):
                assert probe.operation_id == allowed.operation_id
                reached_target.set()
                assert abandon_observation.wait(timeout=120)

            def original_workflow_guard(connection):
                assert connection.info.backend_pid == session_pid
                return runtime.permits_verified_dispatch(connection, claim)

            hooks.setattr(original_actions, "_observe_prepared_effect", interrupted_observation)
            started = time.monotonic()
            ha.stage = "dcs_isolation_before_lease_expiry"
            try:
                ha.fault("isolate-dcs", former)
                leader_isolated = ha.observe_election()
                assert leader_isolated["leader"] == former
                assert leader_isolated["leader_lease"] == leader_before["leader_lease"]
                send = tasks.submit(
                    original_actions.execute_prepared_effect, allowed, workflow_principal,
                    workflow_guard=original_workflow_guard,
                )
                assert reached_target.wait(timeout=8)
                allowed_elapsed = round(time.monotonic() - started, 3)
                ha.stage = "dcs_isolation_old_lease_target_commit"
                leader_after_send = ha.observe_election()
                assert leader_after_send["leader"] == former
                assert leader_after_send["leader_lease"] == leader_before["leader_lease"]
                assert target_operation(business, allowed) == ("transition-allowed", 0, "approved", "applied", 1)
                before_promotion = success(account.owner.get(workflow_path))
                assert before_promotion["status"] == "running"
                assert {item["workflow_step"]: item["status"] for item in before_promotion["steps"]} == {
                    "write": "running", "review": "queued",
                }

                ha.stage = "dcs_isolation_unconfirmed_commit"
                with withhold_acknowledgement(ha, former):
                    uncertain = tasks.submit(unconfirmed_actions.execute_prepared_effect, unconfirmed, principal)
                    assert sync_wait(ha, former, uncertain, backend_pid=unconfirmed_pid) == unconfirmed_pid
                    assert target_operation(business, unconfirmed) is None
                    with ha.connect(node=former) as administrator:
                        assert administrator.execute(
                            "SELECT pg_cancel_backend(%s) AS ok", (unconfirmed_pid,)
                        ).fetchone()["ok"]
                    with pytest.raises(CommitUnconfirmed):
                        uncertain.result(timeout=7)
                    local_marker = transition_outbox(ha, former, unconfirmed)
                    assert local_marker["dispatch_marked"] and local_marker["operation_id"] == unconfirmed.operation_id

                ha.stage = "dcs_partition_promotion"
                replacement = ha.wait_primary(eligible)
                assert replacement != former
                elected = ha.observe_election()
                assert elected["leader"] == replacement and elected["leader_lease"] != leader_before["leader_lease"]
                promotion_elapsed = round(time.monotonic() - started, 3)
                ha.stage = "dcs_partition_replication_reattachment"
                ha.wait_synced(expected=replacement)
                assert ha.direct_read_only(former)
                with pytest.raises((psycopg.OperationalError, PoolTimeout)):
                    original_actions.execute_prepared_effect(stale, principal)
                assert target_operation(business, stale) is None
                stale_write_rejected_elapsed = round(time.monotonic() - started, 3)
            finally:
                abandon_observation.set()
            send.result(timeout=10)

        ha.stage = "dcs_partition_reconcile_on_successor"
        successor, recovery, _ = open_runtime(replacement)
        copied = transition_outbox(ha, replacement, unconfirmed)
        assert copied["operation_id"] == unconfirmed.operation_id and not copied["processed"]
        assessed = recovery.reconcile(principal, unconfirmed.action_id)
        if copied["dispatch_marked"]:
            # The target has no authoritative outcome for the consumed marker yet.
            assert assessed["state"] == "DISPATCHED" and assessed["verification_state"] is None
        else:
            assert assessed["verification_state"] == "CANCELLED_BEFORE_EFFECT"
            assert assessed["observation"]["operation_id"] == unconfirmed.operation_id
        allowed_path = f"/v1/actions/{allowed.action_id}"

        def reconcile_original():
            response = recovery.reconcile(principal, allowed.action_id)
            return response if response["verification_state"] == "VERIFIED_SUCCESS" else None

        wait_for(reconcile_original, "the original transition operation's independent receipt", seconds=25)

        transient_reads = {"receipt": 0, "workflow": 0}

        def read_after_reconnect(path, kind):
            def read():
                response = account.owner.get(path)
                if response.status_code == 503:
                    transient_reads[kind] += 1
                    return None
                return success(response)

            return wait_for(read, f"the existing API pool to serve the {kind} from the successor", seconds=25)

        receipt = read_after_reconnect(allowed_path + "/receipt", "receipt")
        assert receipt["sha256"] == digest_json(receipt["receipt"])
        assert receipt["receipt"]["observation"]["operation_id"] == allowed.operation_id
        assert work_once(RuntimeStore(successor), account.tenant, "transition-successor-worker", 12)
        resumed = read_after_reconnect(workflow_path, "workflow")
        assert resumed["status"] == "succeeded"
        assert {item["workflow_step"]: item["status"] for item in resumed["steps"]} == {
            "write": "succeeded", "review": "succeeded",
        }
        assert resumed["id"] == before_promotion["id"]
        assert business["calls"]["transition-allowed"] == 1
        assert business["calls"]["transition-unconfirmed"] == business["calls"]["transition-stale"] == 0
        assert target_operation(business, unconfirmed) is None

    return {
        "client_socket_remained_usable_at_isolation": True, "former_primary_write_rejected_after_promotion": True,
        "target_calls": 0, "elapsed_seconds_until_promoted_and_write_rejected": stale_write_rejected_elapsed,
        "authority_observations": [leader_before, leader_isolated, leader_after_send, elected],
        "elapsed_until_allowed_target_commit_seconds": allowed_elapsed, "elapsed_until_promotion_seconds": promotion_elapsed,
        "old_lease_acknowledged_effect": {
            "operation_id": allowed.operation_id, "target_calls": 1, "receipt_sha256": receipt["sha256"],
            "original_workflow_id": resumed["id"], "workflow_status_before": before_promotion["status"],
            "workflow_status_after": resumed["status"], "same_preconnected_backend_used": True,
        },
        "unconfirmed_effect": {
            "operation_id": unconfirmed.operation_id, "target_calls": 0, "commit_result": "unconfirmed",
            "marker_visible_on_former": local_marker["dispatch_marked"],
            "marker_visible_on_successor": copied["dispatch_marked"],
            "state_after_successor_observation": assessed["state"],
            "outcome_after_successor_observation": assessed["verification_state"],
        },
        "rejected_stale_effect": {"operation_id": stale.operation_id, "target_calls": 0},
        "transient_api_reads_until_pool_reconnect": transient_reads,
    }
