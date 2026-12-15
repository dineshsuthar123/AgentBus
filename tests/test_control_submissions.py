"""Cross-worker, crash, retention and authorization tests for local run admission."""
from __future__ import annotations

import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agentbus.config import AgentBusConfig
from agentbus.control.app import ControlAppContext, create_app
from agentbus.control.errors import ControlPlaneForbiddenError
from agentbus.control.models import RunCreateRequest
from agentbus.control.services import ControlQueryService
from agentbus.control.submissions import embedded_caller, submission_identity
from agentbus.control.supervisor import AgentBusRunBackend, BackgroundRunSupervisor
from agentbus.execution.models import RunStatus, utc_now
from agentbus.execution.state_store import (
    StateStore,
    StateStoreError,
    SubmissionConflictError,
    SubmissionContextError,
)
from agentbus.tools.protocol import ToolResourceBudget

KEY = "unique-opaque-request-id"
TOKEN = "local-test-only-session-credential-1"
RUNS = "/api/v1/runs"
LOOKUP = "/api/v1/run-requests/resolve"


@pytest.fixture
def config(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
    return AgentBusConfig(
        workspace_dir=str(workspace), state_db=str(tmp_path / "state.db"),
        provider_name="deterministic",
    )


def intent(config, **options):
    return RunCreateRequest(**{
        "workspace": config.workspace_dir, "task": "A bounded task",
        "submission_key": KEY, "provider": "deterministic",
        "metadata": {"z": False, "a": ["private-tag"]}, **options,
    })


def client(config, token, effects):
    backend = AgentBusRunBackend(config, reconcile_interrupted=True)
    backend.execute_new = lambda request, run_id: effects.append(run_id)
    app = create_app(
        token=token, query_service=ControlQueryService(config, backend.store),
        supervisor=BackgroundRunSupervisor(backend),
        context=ControlAppContext("local", "127.0.0.1", 43123, utc_now(), config.state_db),
    )
    return TestClient(app, base_url="http://127.0.0.1:43123")


@pytest.mark.parametrize("key", ["", "short", "a" * 129, "invalid / key !!!!", "a" * 15 + "\u00e9"])
def test_keys_are_bounded_unambiguous_ascii(key):
    with pytest.raises(ValidationError):
        RunCreateRequest(task="x", workspace=".", submission_key=key)


def test_lookup_is_read_only_and_current_authentication_is_mandatory(config):
    effects = []
    payload = intent(config).model_dump(mode="json")
    old = {"Authorization": f"Bearer {TOKEN}"}
    with client(config, TOKEN, effects) as http:
        assert http.post(LOOKUP, json=payload, headers=old).status_code == 404
        assert http.post(LOOKUP, json={**payload, "submission_key": None}, headers=old).status_code == 409
        assert not StateStore(config.state_db).list_runs()
        original = http.post(RUNS, json=payload, headers=old)
        assert original.status_code == 202
        first = original.json()
        for route in (LOOKUP, RUNS):
            assert http.post(route, json=payload).status_code == 403
        bootstrap = "http://127.0.0.1:43124"
        ticket = http.app.state.browser_sessions.ticket(bootstrap, None)
        http.post("/studio/session/exchange", data={"code": ticket},
                  headers={"Origin": bootstrap}, follow_redirects=False)
        studio = {"Origin": "http://127.0.0.1:43123", "Sec-Fetch-Site": "same-origin"}
        assert http.get("/api/v1/info", headers=studio).status_code == 200
        for route in (LOOKUP, RUNS):
            denied = http.post(route, headers=studio, json=payload)
            assert denied.status_code == 403
            assert first["run_id"] not in denied.text
    assert effects == [first["run_id"]]

    # A client lost the response. A fresh session under the same local owner
    # may resolve the interrupted run, but neither route dispatches it again.
    with client(config, TOKEN + "new", effects) as http:
        for route, code in ((LOOKUP, 200), (RUNS, 202)):
            assert http.post(route, json=payload, headers=old).status_code == 403
            result = http.post(route, json=payload,
                               headers={"Authorization": f"Bearer {TOKEN}new"})
            assert result.status_code == code
            assert result.json() == {**first, "status": "failed"}
    assert effects == [first["run_id"]]
    run = StateStore(config.state_db).get_run(first["run_id"])
    assert KEY not in str(run.metadata) and "private-tag" not in str(run.metadata)


@pytest.mark.parametrize("durable", [True, False])
def test_concurrent_authorized_duplicate_runs_execute_once_at_capacity(config, durable):
    backends = [AgentBusRunBackend(config) for _ in range(2)]
    supervisors = [BackgroundRunSupervisor(item, max_background_runs=1) for item in backends]
    effects = []
    release = threading.Event()
    started = threading.Event()
    barrier = threading.Barrier(6)

    def execute(request, run_id):
        effects.append(run_id)
        started.set()
        release.wait(timeout=20)

    def submit(i):
        barrier.wait(timeout=10)
        return supervisors[i % 2].submit(intent(config, durable=durable), authorize=lambda: "alice")

    for backend in backends:
        backend.execute_new = execute
    try:
        with ThreadPoolExecutor(max_workers=6) as callers:
            results = list(callers.map(submit, range(6)))
        assert started.wait(timeout=5)
        assert all(item == results[0] for item in results)
        assert effects == [results[0].run_id]
        assert len(backends[0].store.list_runs()) == 1
        for supervisor in supervisors:
            with pytest.raises(SubmissionContextError):
                supervisor.submit(intent(config, durable=durable), authorize=lambda: "bob")
    finally:
        release.set()
        for supervisor in supervisors:
            supervisor.shutdown()


def test_complete_effective_intent_and_policy_are_bound(config, tmp_path):
    effects = []
    headers = {"Authorization": f"Bearer {TOKEN}"}
    payload = intent(config).model_dump(mode="json")
    other = tmp_path / "another"
    other.mkdir()
    with client(config, TOKEN, effects) as http:
        first = http.post(RUNS, json=payload, headers=headers).json()
        alias = {**payload, "workspace": str(config.workspace_path / "a" / ".."),
                 "metadata": {"a": ["private-tag"], "z": False}}
        assert http.post(LOOKUP, json=alias, headers=headers).json()["run_id"] == first["run_id"]
        for change in (
            {"workspace": str(other)}, {"task": "Other"}, {"metadata": {}},
            {"tags": ["another"]}, {"retry_limit": 1}, {"role_models": {"coder": "another"}},
            {"durable": True}, {"tool_budget": {"invocations_per_task": 2}},
        ):
            denied = http.post(RUNS, json={**payload, **change}, headers=headers)
            assert denied.status_code == 409, change
            assert first["run_id"] not in denied.text
    with client(replace(config, max_steps=17), TOKEN, effects) as http:
        assert http.post(RUNS, json=payload, headers=headers).status_code == 409
    policy = replace(config, tool_resource_budget=ToolResourceBudget(invocations_per_task=3))
    with client(policy, TOKEN, effects) as http:
        assert http.post(LOOKUP, json=payload, headers=headers).status_code == 403
        assert http.post(f"{RUNS}/{first['run_id']}/resume", headers=headers).status_code == 403
    assert effects == [first["run_id"]]


def test_worker_rechecks_authority_and_fails_closed_before_dispatch(config):
    backend = AgentBusRunBackend(config)
    supervisor = BackgroundRunSupervisor(backend)
    effects = []
    backend.execute_new = lambda request, run_id: effects.append(run_id)

    def authorize():
        if threading.current_thread() != threading.main_thread():
            raise ControlPlaneForbiddenError("Session expired.")
        return "alice"

    run = supervisor.submit(intent(config), authorize=authorize)
    supervisor.shutdown()
    assert not effects
    assert backend.store.get_run(run.run_id).status == RunStatus.FAILED
    assert "control_dispatch_blocked" in [
        row["event_type"] for row in backend.store.list_events(run.run_id)
    ]


def test_transaction_rollback_before_receipt_and_restart_after_commit(config, monkeypatch):
    backend = AgentBusRunBackend(config)
    request = intent(config, durable=True)
    identity = submission_identity(
        request, backend._config_for(request), backend.control_context(embedded_caller),
    )
    with monkeypatch.context() as patch:
        def fail(*args):
            raise sqlite3.OperationalError("controlled interruption")
        patch.setattr(backend.store, "_insert_event", fail)
        with pytest.raises(StateStoreError):
            backend.reserve(request, "before", identity)
    assert not backend.store.list_runs()
    assert backend.store.resolve_submission(identity) is None
    backend.reserve(request, "after", identity)
    backend.shutdown()
    restarted = AgentBusRunBackend(config, reconcile_interrupted=True)
    supervisor = BackgroundRunSupervisor(restarted)
    try:
        assert restarted.reconciled_submissions == ("after",)
        assert supervisor.submit(request).run_id == "after"
        assert supervisor.resolve_submission(request).status == "failed"
        assert not supervisor.has_active_runs()
        with sqlite3.connect(config.state_db) as db:
            db.execute("DELETE FROM runs WHERE run_id = 'after'")
        with pytest.raises(SubmissionConflictError, match="remains reserved"):
            supervisor.submit(request)
        assert not restarted.store.list_runs()
    finally:
        supervisor.shutdown()


def test_backup_quarantined_until_offline_operator_review(config, tmp_path):
    original = StateStore(config.state_db)
    target = original.backup(tmp_path / "restore.db")
    assert original.restore_review_id() is None
    backend = AgentBusRunBackend(config, StateStore(target), reconcile_interrupted=True)
    supervisor = BackgroundRunSupervisor(backend)
    try:
        review_id = backend.store.restore_review_id()
        assert review_id
        with pytest.raises(StateStoreError):
            backend.store.acknowledge_restore("wrong-id")
        for operation in (supervisor.resolve_submission, supervisor.submit):
            with pytest.raises(SubmissionContextError, match="restore"):
                operation(intent(config))
        with pytest.raises(SubmissionContextError, match="restore"):
            supervisor.resume("run-id")
        backend.store.acknowledge_restore(review_id)
        assert backend.store.restore_review_id() is None
        with pytest.raises(StateStoreError):
            backend.store.acknowledge_restore(review_id)
    finally:
        supervisor.shutdown()


def test_non_durable_execution_finishes_once_and_legacy_requests_stay_distinct(config, monkeypatch):
    effects = []
    monkeypatch.setattr("agentbus.control.supervisor.AgentLoop.run",
                        lambda self, task: effects.append(task) or "done")
    request = intent(config, workflow="single")
    ids = []
    for key in (KEY, KEY, None, None):
        backend = AgentBusRunBackend(config, reconcile_interrupted=True)
        supervisor = BackgroundRunSupervisor(backend)
        run = supervisor.submit(request.model_copy(update={"submission_key": key}))
        supervisor.shutdown()
        assert backend.store.get_run(run.run_id).status == RunStatus.SUCCEEDED
        ids.append(run.run_id)
    assert ids[0] == ids[1]
    assert len(set(ids)) == len(effects) == 3
