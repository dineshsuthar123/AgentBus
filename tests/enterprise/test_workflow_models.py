"""Prove model workflow dispatch and held-usage recovery on PostgreSQL and TCP."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.db import Database
from agentbus.enterprise.model_broker import load_model_providers
from agentbus.enterprise.model_broker.store import ModelBroker
from agentbus.enterprise.runtime.model_steps import load_model_prompts
from agentbus.enterprise.runtime.store import RuntimeStore
from agentbus.enterprise.runtime.worker import work_once
from agentbus.enterprise.runtime.workflow_models import MODEL_HANDLER, MODEL_POOL

from test_control_plane import add_agent, add_member, client, network_app, psycopg, success, tenants  # noqa: F401
from test_model_broker import (
    HELD, MODELS, OUTPUT, PRICE, PROMPT, REQUESTS, RESULT, TOKENS,
    ProviderPeer, binding, configure, dispatch, fixtures, reserve, settings_app,
)


def publish(owner, *, approval=False, dependency=False):
    step = {"id": "generate", "kind": MODEL_HANDLER, "max_attempts": 2,
            "payload": {"model_id": "demo", "prompt_ref": "approved"}}
    if approval:
        step["approval_role"] = "approver"
    steps = [step]
    if dependency:
        steps.append({"id": "read-receipt", "kind": "digest.verify.v1", "max_attempts": 1,
                      "payload": {"document": 1, "expected_sha256": digest_json(1)}, "depends_on": ["generate"]})
    result = success(owner.put("/v1/runtime/workflow-definitions/model-flow",
                               json={"name": "Model result digest", "steps": steps, "expected_revision": 0}), 201)
    assert result["definition"]["steps"][0]["pool"] == MODEL_POOL


def launch(service, request_id, key="reserved-model-workflow"):
    return service.post("/v1/runtime/workflow-runs", json={
        "definition_id": "model-flow", "revision": 1, "idempotency_key": key,
        "attempt_budget": 3, "model_request_bindings": {"generate": request_id},
    })


def run_view(owner, run_id):
    return success(owner.get(f"/v1/runtime/workflow-runs/{run_id}"))


def test_workflow_pins_model_reservation_and_settles_once(fixtures, monkeypatch):
    monkeypatch.delenv("SYNDRA_ENTERPRISE_MODEL_WORKFLOWS", raising=False)
    first, second, settings, path, _ = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with (
            network_app(settings_app(settings, path)) as address,
            client(address, first["credential"]["token"]) as owner,
            client(address, second["credential"]["token"]) as foreign,
        ):
            configure(owner)
            publish(owner, approval=True, dependency=True)
            publish(foreign)
            approver = add_member(owner, "model-reviewer", "approver")
            _, local = add_agent(owner, "model.generate")
            _, outside = add_agent(foreign, "model.generate")
            with client(address, local["token"]) as actor, client(address, outside["token"]) as outsider:
                request_id = success(reserve(actor), 201)["id"]
                assert launch(actor, request_id).json()["detail"] == "WORKFLOW_MODEL_HANDLER_DISABLED"
                monkeypatch.setenv("SYNDRA_ENTERPRISE_MODEL_WORKFLOWS", "1")
                assert launch(outsider, request_id).status_code == 404
                assert launch(owner, request_id).status_code == 403
                run = success(launch(actor, request_id), 202)
                run_id = run["id"]
                assert run["steps"][0]["model_request_id"] == request_id
                assert success(launch(actor, request_id), 202)["id"] == run_id
                another = success(reserve(actor, "other"), 201)["id"]
                assert launch(actor, another).status_code == 409
                assert launch(actor, request_id, "different-workflow-key").status_code == 409
                assert dispatch(actor, request_id).status_code == 409

                db = Database(settings.dsn)
                db.open()
                try:
                    runtime = RuntimeStore(db)
                    broker = ModelBroker(db, load_model_providers(str(path), preview=True))
                    prompts = {(first["tenant_id"], "approved"): PROMPT}
                    with pytest.raises(psycopg.errors.CheckViolation, match="guarded workflow step"):
                        # The database also stops a pre-upgrade API writer lacking the binding check.
                        with db.transaction(first["tenant_id"]) as conn:
                            conn.execute(
                                """UPDATE model_requests SET state = 'dispatched', dispatch_policy_version = 1,
                                    dispatch_deadline = clock_timestamp() + interval '30 seconds' WHERE id = %s""",
                                (request_id,),
                            )
                    assert not work_once(runtime, first["tenant_id"], "test-worker", 30, pool=MODEL_POOL,
                                         model_broker=broker, model_prompts=prompts)
                    assert not peer.calls
                    with client(address, approver) as reviewer:
                        success(reviewer.post(f"/v1/runtime/workflow-runs/{run_id}/steps/generate/approval", json={
                            "decision": "approve", "fingerprint": run["steps"][0]["approval_fingerprint"],
                        }))
                    peer.hold = True
                    with ThreadPoolExecutor(max_workers=1) as workers:
                        current = workers.submit(work_once, runtime, first["tenant_id"], "test-worker", 30,
                                                 pool=MODEL_POOL, model_broker=broker, model_prompts=prompts)
                        try:
                            assert peer.entered.wait(timeout=5)
                            repeated = success(dispatch(actor, request_id))
                            assert repeated["state"] == "dispatched" and "output" not in repeated
                        finally:
                            peer.release.set()
                        assert current.result(timeout=8)
                    assert work_once(runtime, first["tenant_id"], "dependent-worker", 30)
                    result = run_view(owner, run_id)
                    assert result["status"] == "succeeded"
                    step = result["steps"][0]
                    assert step["result"] == {
                        "model_request_id": request_id, "model_state": "settled", "outcome_code": "provider_reported",
                        "input_tokens": 11, "output_tokens": 4, "actual_nano_usd": RESULT,
                        "usage_source": "provider_reported", "output_digest": digest_json(OUTPUT),
                    }
                    assert [item["status"] for item in result["steps"]] == ["succeeded", "succeeded"]
                    assert PROMPT not in str(result) and OUTPUT not in str(result)
                    assert success(dispatch(actor, request_id))["state"] == "settled"
                    assert len(peer.calls) == 1
                    current = success(owner.get(MODELS + "/budget"))["usage"]
                    assert current["used_nano_usd"] == RESULT and current["held_nano_usd"] == HELD

                    wrong_input = success(launch(actor, another, "wrong-prompt-workflow"), 202)
                    with client(address, approver) as reviewer:
                        success(reviewer.post(f"/v1/runtime/workflow-runs/{wrong_input['id']}/steps/generate/approval", json={
                            "decision": "approve", "fingerprint": wrong_input["steps"][0]["approval_fingerprint"],
                        }))
                    assert work_once(runtime, first["tenant_id"], "test-worker", 30, pool=MODEL_POOL,
                                     model_broker=broker, model_prompts={(first["tenant_id"], "approved"): "changed"})
                    refused = run_view(owner, wrong_input["id"])
                    assert refused["status"] == "failed"
                    assert refused["steps"][0]["error_code"] == "WORKFLOW_MODEL_PERMIT_DENIED"
                    assert success(actor.get(f"{REQUESTS}/{another}"))["state"] == "reserved"
                    assert len(peer.calls) == 1
                finally:
                    db.close()


@pytest.mark.parametrize("change", ("model_policy", "credential", "stale_fence"))
def test_changed_authority_cannot_consume_the_workflow_model_permit(fixtures, monkeypatch, change):
    first, _, settings, path, _ = fixtures
    monkeypatch.setenv("SYNDRA_ENTERPRISE_MODEL_WORKFLOWS", "1")
    tenant = first["tenant_id"]
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(tenant, origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner)
            publish(owner)
            agent, credential = add_agent(owner, "model.generate")
            with client(address, credential["token"]) as actor:
                request_id = success(reserve(actor), 201)["id"]
                run = success(launch(actor, request_id), 202)
            db = Database(settings.dsn)
            db.open()
            try:
                runtime = RuntimeStore(db)
                broker = ModelBroker(db, load_model_providers(str(path), preview=True))
                claim = runtime.claim(tenant, "first-model-worker", 30, pool=MODEL_POOL)
                assert claim is not None
                if change == "model_policy":
                    result = success(owner.put(MODELS + "/policies/demo", json={
                        **PRICE, "expected_revision": 1, "input_nano_usd": 5,
                    }))
                    assert result["revision"] == 2
                elif change == "credential":
                    success(owner.delete(f"/v1/agents/{agent}/credentials/{credential['id']}"), 204)
                else:
                    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as admin:
                        admin.execute("UPDATE syndra_enterprise.runtime_jobs SET lease_expires_at = clock_timestamp() "
                                      "WHERE id = %s", (claim.job_id,))
                    assert runtime.claim(tenant, "replacement-model-worker", 30, pool=MODEL_POOL) is None
                    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as admin:
                        admin.execute("UPDATE syndra_enterprise.runtime_jobs SET available_at = clock_timestamp() "
                                      "WHERE id = %s", (claim.job_id,))
                    replacement = runtime.claim(tenant, "replacement-model-worker", 30, pool=MODEL_POOL)
                    assert replacement is not None and replacement.fence > claim.fence
                assert runtime.prepare_model_job(claim, broker, {(tenant, "approved"): PROMPT}) is None
                with db.transaction(tenant) as conn:
                    job = conn.execute("SELECT effect_started FROM runtime_jobs WHERE id = %s",
                                       (claim.job_id,)).fetchone()
                    assert not job["effect_started"]
                assert success(owner.get(f"{REQUESTS}/{request_id}"))["state"] == "reserved"
                assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == HELD
                assert run_view(owner, run["id"])["status"] == ("running" if change == "stale_fence" else "failed")
                assert not peer.calls
            finally:
                db.close()


def test_local_deadline_after_workflow_permit_releases_the_hold(fixtures, monkeypatch):
    first, _, settings, path, _ = fixtures
    monkeypatch.setenv("SYNDRA_ENTERPRISE_MODEL_WORKFLOWS", "1")
    tenant = first["tenant_id"]
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(tenant, origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner, tokens=TOKENS, nano=HELD)
            publish(owner)
            _, credential = add_agent(owner, "model.generate")
            with client(address, credential["token"]) as actor:
                request_id = success(reserve(actor), 201)["id"]
                run = success(launch(actor, request_id), 202)
                db = Database(settings.dsn)
                db.open()
                try:
                    runtime = RuntimeStore(db)
                    broker = ModelBroker(db, load_model_providers(str(path), preview=True))
                    prepare = runtime.prepare_model_job

                    def prepare_near_deadline(*args):
                        prepared = prepare(*args)
                        assert prepared is not None
                        issued = success(owner.get(f"{REQUESTS}/{request_id}"))
                        assert issued["state"] == "dispatched" and issued["dispatch_policy_version"] is not None
                        assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == HELD
                        # Simulate the remaining transport window elapsing with a live workflow lease.
                        prepared.row["dispatch_deadline"] = datetime.now(timezone.utc)
                        return prepared

                    monkeypatch.setattr(runtime, "prepare_model_job", prepare_near_deadline)
                    assert work_once(runtime, tenant, "model-worker", 30, pool=MODEL_POOL,
                                     model_broker=broker, model_prompts={(tenant, "approved"): PROMPT})
                    assert not work_once(runtime, tenant, "model-worker", 30, pool=MODEL_POOL,
                                         model_broker=broker, model_prompts={(tenant, "approved"): PROMPT})
                    with db.transaction(tenant) as conn:
                        event = conn.execute(
                            "SELECT details FROM audit_events WHERE target_id = %s AND kind = 'model.request.expired'",
                            (request_id,),
                        ).fetchone()
                        assert event["details"] == {"outcome_code": "local_dispatch_deadline"}
                finally:
                    db.close()
                workflow = run_view(owner, run["id"])
                assert workflow["status"] == "failed"
                step = workflow["steps"][0]
                assert step["status"] == "failed" and step["attempt"] == 1
                assert step["error_code"] == "WORKFLOW_MODEL_DEADLINE"
                assert step["result"] == {
                    "model_request_id": request_id, "model_state": "expired", "outcome_code": "local_dispatch_deadline",
                }
                expired = success(actor.get(f"{REQUESTS}/{request_id}"))
                assert expired["state"] == "expired" and expired["outcome_code"] == "local_dispatch_deadline"
                assert expired["dispatch_deadline"] is None and expired["dispatch_policy_version"] is None
                assert success(dispatch(actor, request_id))["state"] == "expired"
                usage = success(owner.get(MODELS + "/budget"))["usage"]
                assert usage["held_nano_usd"] == usage["held_tokens"] == 0
                assert usage["used_nano_usd"] == usage["used_tokens"] == 0
                assert success(reserve(actor, "fresh-capacity"), 201)["state"] == "reserved"
                assert not peer.calls


@pytest.mark.parametrize("phase", ("after_permit", "after_provider"))
def test_worker_process_loss_never_dispatches_bound_model_again(fixtures, tmp_path, monkeypatch, phase):
    first, _, settings, path, _ = fixtures
    monkeypatch.setenv("SYNDRA_ENTERPRISE_MODEL_WORKFLOWS", "1")
    peer = ProviderPeer()
    prompt_path = tmp_path / "private-model-prompts.json"
    prompt_path.write_text(json.dumps({first["tenant_id"]: {"approved": PROMPT}}), encoding="utf-8")
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner, tokens=TOKENS, nano=HELD)
            publish(owner)
            _, cred = add_agent(owner, "model.generate")
            with client(address, cred["token"]) as actor:
                request_id = success(reserve(actor), 201)["id"]
                run = success(launch(actor, request_id), 202)
                program = """
import asyncio
import os

from agentbus.enterprise.db import Database
from agentbus.enterprise.model_broker import load_model_providers
from agentbus.enterprise.model_broker.store import ModelBroker
from agentbus.enterprise.runtime.model_steps import load_model_prompts
from agentbus.enterprise.runtime.store import RuntimeStore

db = Database(os.environ["SYNDRA_ENTERPRISE_DSN"])
db.open()
runtime = RuntimeStore(db)
tenant = os.environ["SYNDRA_ENTERPRISE_WORKER_TENANTS"]
broker = ModelBroker(db, load_model_providers(os.environ["SYNDRA_ENTERPRISE_MODEL_PROVIDERS"], preview=True))
prompts = load_model_prompts(os.environ["SYNDRA_ENTERPRISE_WORKER_MODEL_PROMPTS_FILE"])
claim = runtime.claim(tenant, "model-interrupted", 30, pool="model-reservations")
assert claim is not None
prepared = runtime.prepare_model_job(claim, broker, prompts)
assert prepared is not None
if os.environ["FIXTURE_PHASE"] == "after_provider":
    result = asyncio.run(prepared.call(broker))
    assert result.outcome_code == "provider_reported"
os._exit(22)
"""
                process = subprocess.run([sys.executable, "-c", program], check=False, timeout=30, env={
                    **os.environ, "SYNDRA_ENTERPRISE_DSN": settings.dsn,
                    "SYNDRA_ENTERPRISE_WORKER_TENANTS": first["tenant_id"],
                    "SYNDRA_ENTERPRISE_MODEL_PROVIDERS": str(path),
                    "SYNDRA_ENTERPRISE_WORKER_MODEL_PROMPTS_FILE": str(prompt_path), "FIXTURE_PHASE": phase,
                })
                assert process.returncode == 22
                assert len(peer.calls) == (1 if phase == "after_provider" else 0)
                assert success(actor.get(f"{REQUESTS}/{request_id}"))["state"] == "dispatched"
                with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as admin:
                    admin.execute("UPDATE syndra_enterprise.runtime_jobs SET lease_expires_at = clock_timestamp() "
                                  "WHERE id = %s", (run["steps"][0]["id"],))
                    admin.execute("UPDATE syndra_enterprise.model_requests SET dispatch_deadline = clock_timestamp() "
                                  "WHERE id = %s", (request_id,))
                db = Database(settings.dsn)
                db.open()
                try:
                    runtime = RuntimeStore(db)
                    broker = ModelBroker(db, load_model_providers(str(path), preview=True))
                    assert not work_once(runtime, first["tenant_id"], "replacement-model-worker", 30, pool=MODEL_POOL,
                                         model_broker=broker, model_prompts=load_model_prompts(str(prompt_path)))
                finally:
                    db.close()
                settled = run_view(owner, run["id"])
                assert settled["status"] == "uncertain"
                assert settled["steps"][0]["attempt"] == 1
                assert settled["steps"][0]["error_code"] == "WORKFLOW_MODEL_OUTCOME_UNCONFIRMED"
                assert success(actor.get(f"{REQUESTS}/{request_id}"))["state"] == "uncertain"
                assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == HELD
                assert reserve(actor, "cannot-spend-unknown-hold").status_code == 429
                assert len(peer.calls) == (1 if phase == "after_provider" else 0)
