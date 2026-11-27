"""Real PostgreSQL reservations and TCP model provider contract tests."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from test_control_plane import (
    Settings, add_agent, add_member, client, create_app, network_app, psycopg, success, tenants,
)

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from agentbus.enterprise.model_broker import create_model_broker_router, load_model_providers
from agentbus.enterprise.model_broker.providers import PROVIDER_PATHS

MODELS = "/v1/models"
REQUESTS = MODELS + "/requests"
PROMPT = "a private fixture prompt"
OUTPUT = "a private fixture response"
PRICE = {"expected_revision": 0, "max_input_tokens": 128, "max_output_tokens": 12,
         "input_nano_usd": 3, "output_nano_usd": 19}
HELD = 536
TOKENS = 136
RESULT = 109


class ProviderPeer:
    def __init__(self):
        self.app = FastAPI()
        self.calls = []
        self.status = 200
        self.hold = False
        self.entered = Event()
        self.release = Event()
        self.input_tokens = 11
        self.output_tokens = 4
        self.response_model = "vendor-test-model"
        self.redirected = 0
        self.closed = Event()

        async def operation(request: Request):
            payload = await request.json()
            self.calls.append((request.url.path, request.headers.get("Authorization"), request.headers.get("api-key"), payload))
            self.entered.set()
            deadline = asyncio.get_running_loop().time() + 7
            while self.hold and not self.release.is_set() and asyncio.get_running_loop().time() < deadline:
                if await request.is_disconnected():
                    self.closed.set()
                    break
                await asyncio.sleep(0.025)
            if self.status == 307:
                return JSONResponse({}, status_code=307, headers={"Location": "/unexpected"})
            if self.status != 200:
                return JSONResponse({"error": "private provider diagnostic"}, status_code=self.status)
            if request.url.path == "/api/generate":
                return {"model": self.response_model, "done": True, "response": OUTPUT, "prompt_eval_count": self.input_tokens,
                        "eval_count": self.output_tokens}
            return {"model": self.response_model, "choices": [{"message": {"content": OUTPUT}}],
                    "usage": {"prompt_tokens": self.input_tokens, "completion_tokens": self.output_tokens,
                              "total_tokens": self.input_tokens + self.output_tokens}}

        async def unexpected():
            self.redirected += 1
            return {}

        self.app.post("/unexpected")(unexpected)
        for path in PROVIDER_PATHS.values():
            self.app.post(path)(operation)


def binding(tenant: str, origin: str, model_id: str = "demo", provider: str = "openai_compatible", *,
            credential_env: str = "SYNDRA_MODEL_TEST_CREDENTIAL") -> dict:
    return {"tenant_id": tenant, "model_id": model_id, "provider": provider,
            "endpoint": origin + PROVIDER_PATHS[provider], "provider_model": "vendor-test-model",
            "credential_env": credential_env}


def settings_app(settings: Settings, path):
    application = create_app(settings)
    application.include_router(create_model_broker_router(load_model_providers(str(path), preview=True)))
    return application


def configure(owner, *, model="demo", tokens=1_000, nano=10_000):
    budget = success(owner.put(MODELS + "/budget", json={
        "expected_revision": 0, "monthly_tokens": tokens, "monthly_nano_usd": nano,
    }))
    assert budget["budget"]["revision"] == 1
    policy = success(owner.put(MODELS + f"/policies/{model}", json=PRICE))
    assert policy["revision"] == 1
    allow(owner, model=model)


def allow(owner, *, model="demo", effect="ALLOW"):
    success(owner.post("/v1/policies", json={"rules": [
        {"name": "Model permit", "operation": "model.generate", "resource": f"model:{model}", "effect": effect},
    ]}), 201)


def reserve(service, key="one", *, model="demo", prompt=PROMPT, output=8):
    return service.post(REQUESTS, json={"model_id": model, "idempotency_key": key,
                                        "prompt": prompt, "max_output_tokens": output})


def dispatch(service, request_id, prompt=PROMPT):
    return service.post(f"{REQUESTS}/{request_id}/dispatch", json={"prompt": prompt})


@pytest.fixture
def fixtures(tenants, tmp_path, monkeypatch):
    secret = "fixture-only-model-credential"
    monkeypatch.setenv("SYNDRA_MODEL_TEST_CREDENTIAL", secret)
    monkeypatch.setenv("SYNDRA_MODEL_OTHER_CREDENTIAL", "fixture-only-other-credential")
    (first, second), settings = tenants
    path = tmp_path / "operators-models.json"
    return first, second, settings, path, secret


@pytest.mark.parametrize("kind", PROVIDER_PATHS)
def test_provider_contract_actual_usage_and_tenant_privacy(fixtures, kind):
    first, second, settings, path, secret = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        model = binding(first["tenant_id"], origin, provider=kind)
        if kind == "azure_openai":
            peer.response_model = "azure-model-snapshot"
            model["response_model"] = peer.response_model
        path.write_text(json.dumps([
            model,
            binding(second["tenant_id"], origin, credential_env="SYNDRA_MODEL_OTHER_CREDENTIAL", model_id="other"),
        ]), encoding="utf-8")
        with (
            network_app(settings_app(settings, path)) as address,
            client(address, first["credential"]["token"]) as owner,
            client(address, second["credential"]["token"]) as outsider,
        ):
            assert [item["model_id"] for item in success(owner.get(MODELS + "/catalog"))["items"]] == ["demo"]
            assert owner.put(MODELS + "/policies/other", json=PRICE).status_code == 404
            assert outsider.put(MODELS + "/policies/demo", json=PRICE).status_code == 404
            assert success(owner.get(MODELS + "/catalog"))["items"][0]["enabled"] is False
            configure(owner)
            assert owner.put(MODELS + "/policies/demo", json=PRICE).status_code == 409
            assert reserve(owner).status_code == 403
            _, credential = add_agent(owner, "model.generate")
            with client(address, credential["token"]) as service:
                assert service.get(MODELS + "/catalog").status_code == 403
                assert service.put(MODELS + "/policies/demo", json=PRICE).status_code == 403
                assert reserve(service, output=13).status_code == 422
                assert reserve(service, prompt="x" * 65).status_code == 422
                hold = success(reserve(service), 201)
                request_id = hold["id"]
                assert hold["reserved_tokens"] == TOKENS and hold["reserved_nano_usd"] == HELD
                assert hold["state"] == "reserved" and not peer.calls
                assert success(reserve(service), 201)["id"] == request_id
                assert reserve(service, prompt="changed").status_code == 409
                assert dispatch(service, request_id, "changed").status_code == 409
                assert outsider.get(f"{REQUESTS}/{request_id}").status_code == 404
                result = success(dispatch(service, request_id))
                assert result["state"] == "settled" and result["usage_source"] == "provider_reported"
                assert result["output"] == OUTPUT and result["output_digest"]
                assert (result["input_tokens"], result["output_tokens"], result["actual_nano_usd"]) == (11, 4, RESULT)
                assert "output" not in success(dispatch(service, request_id))
                stored = success(service.get(f"{REQUESTS}/{request_id}"))
                assert "output" not in stored and "request_digest" not in stored and stored["price_revision"] == 1
                assert len(peer.calls) == 1
                endpoint, authorization, key, payload = peer.calls[0]
                assert endpoint == PROVIDER_PATHS[kind]
                if kind == "azure_openai":
                    assert key == secret and authorization is None
                else:
                    assert authorization == "Bearer " + secret and key is None
                assert payload["model"] == "vendor-test-model" and payload["stream"] is False
                if kind == "ollama":
                    assert payload["options"] == {"num_predict": 8} and payload["prompt"] == PROMPT
                else:
                    assert payload["max_completion_tokens"] == 8
                    assert payload["messages"] == [{"role": "user", "content": PROMPT}]
            usage = success(owner.get(MODELS + "/budget"))["usage"]
            assert usage["held_tokens"] == usage["held_nano_usd"] == 0
            assert (usage["used_tokens"], usage["used_nano_usd"]) == (15, RESULT)
            catalog = success(owner.get(MODELS + "/catalog"))["items"][0]
            assert catalog["last_outcome"]["provider_status"] == 200
            outputs = str(catalog) + str(stored) + str(success(owner.get("/v1/audit")))
            assert not any(value in outputs for value in (secret, origin, PROMPT, OUTPUT))


def test_concurrent_reservations_and_dispatch_across_api_instances(fixtures):
    first, _, settings, path, _ = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with (network_app(settings_app(settings, path)) as first_api, network_app(settings_app(settings, path)) as second_api,
              client(first_api, first["credential"]["token"]) as owner):
            configure(owner, tokens=TOKENS, nano=HELD)
            _, credential = add_agent(owner, "model.generate")
            with (client(first_api, credential["token"]) as one, client(second_api, credential["token"]) as two,
                  ThreadPoolExecutor(max_workers=2) as executor):
                responses = [executor.submit(reserve, work, f"key-{i}") for i, work in enumerate((one, two))]
                responses = [pending.result(timeout=8) for pending in responses]
                assert sorted(resp.status_code for resp in responses) == [201, 429]
                held = next(resp.json() for resp in responses if resp.status_code == 201)
                peer.hold = True
                call = executor.submit(dispatch, one, held["id"])
                assert peer.entered.wait(timeout=5)
                prior = success(dispatch(two, held["id"]))
                assert prior["state"] == "dispatched"
                assert "output" not in prior
                assert reserve(two, "third").status_code == 429
                peer.release.set()
                assert success(call.result(timeout=8))["output"] == OUTPUT
                assert len(peer.calls) == 1


def test_unknown_provider_rate_limit_and_configuration_guard(fixtures):
    first, _, settings, path, _ = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner, tokens=1000, nano=HELD)
            _, credential = add_agent(owner, "model.generate")
            auditor = add_member(owner, "audit-check", "auditor")
            with client(address, credential["token"]) as service, client(address, auditor) as audit:
                hold = success(reserve(service), 201)
                record = hold["id"]
                peer.status = 429
                result = success(dispatch(service, record))
                assert result["state"] == "uncertain" and result["outcome_code"] == "provider_rate_limited"
                assert success(dispatch(service, record))["state"] == "uncertain"
                assert success(service.post(f"{REQUESTS}/{record}/cancel"))["state"] == "uncertain"
                assert reserve(service, "more").status_code == 429
                assert len(peer.calls) == 1
                data = {"outcome": "accepted", "evidence_reference": "invoice/period/request-1",
                        "input_tokens": 3, "output_tokens": 1}
                assert audit.post(f"{REQUESTS}/{record}/reconcile", json=data).status_code == 403
                assert service.post(f"{REQUESTS}/{record}/reconcile", json=data).status_code == 403
                assert success(owner.put(MODELS + "/policies/demo", json={
                    **PRICE, "expected_revision": 1, "input_nano_usd": 30,
                }))["revision"] == 2
                balance = success(owner.get(MODELS + "/budget"))["usage"]
                assert balance["held_nano_usd"] == HELD and balance["used_nano_usd"] == 0
                settled = success(owner.post(f"{REQUESTS}/{record}/reconcile", json=data))
                assert settled["actual_nano_usd"] == 28 and settled["price_revision"] == 1
                assert settled["usage_source"] == "operator_attested" and settled["evidence_digest"]
                assert owner.post(f"{REQUESTS}/{record}/reconcile", json=data).status_code == 409
                assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == 0
                assert len(peer.calls) == 1


def test_pre_dispatch_and_inflight_cancellation_and_live_authority(fixtures):
    first, _, settings, path, _ = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner)
            agent, credential = add_agent(owner, "model.generate")
            with client(address, credential["token"]) as service, ThreadPoolExecutor(max_workers=1) as executor:
                reserved = success(reserve(service, "cancelled"), 201)["id"]
                assert success(service.post(f"{REQUESTS}/{reserved}/cancel"))["state"] == "cancelled"
                assert success(dispatch(service, reserved))["state"] == "cancelled"
                assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == 0
                denied = success(reserve(service, "will-deny"), 201)["id"]
                allow(owner, effect="DENY")
                assert dispatch(service, denied).status_code == 403
                allow(owner)
                success(owner.put("/v1/security/lockdown", json={"enabled": True, "reason": "test lock"}))
                assert dispatch(service, denied).status_code == 423
                success(owner.put("/v1/security/lockdown", json={"enabled": False, "reason": "test unlock"}))
                assert not peer.calls
                peer.hold = True
                call_id = success(reserve(service, "active"), 201)["id"]
                call = executor.submit(dispatch, service, call_id)
                assert peer.entered.wait(5)
                assert owner.post(f"{REQUESTS}/{call_id}/reconcile", json={
                    "outcome": "not_accepted", "input_tokens": 0, "output_tokens": 0, "evidence_reference": "fixture",
                }).status_code == 409
                assert success(service.post(f"{REQUESTS}/{call_id}/cancel"))["cancel_requested"]
                cancelled = success(call.result(timeout=7))
                assert cancelled["state"] == "uncertain" and cancelled["outcome_code"] == "local_wait_cancelled"
                assert peer.closed.wait(4)
                assert len(peer.calls) == 1
                revoked = success(reserve(service, "revoked"), 201)["id"]
                success(owner.delete(f"/v1/agents/{agent}/credentials/{credential['id']}"), 204)
                assert dispatch(service, revoked).status_code == 401
                assert len(peer.calls) == 1
                assert success(owner.get(f"{REQUESTS}/{revoked}"))["state"] == "reserved"


def test_lost_process_after_provider_acceptance_retains_reservation(fixtures):
    first, _, settings, path, _ = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner, tokens=TOKENS, nano=HELD)
            _, credential = add_agent(owner, "model.generate")
            with client(address, credential["token"]) as service:
                request_id = success(reserve(service), 201)["id"]
                program = """
import asyncio, os, httpx
from agentbus.enterprise.auth import Authentication
from agentbus.enterprise.db import Database
from agentbus.enterprise.model_broker.providers import generate, load_model_providers
from agentbus.enterprise.model_broker import store
db = Database(os.environ['MODEL_BROKER_TEST_DSN'])
db.open()
store.DISPATCH_LEASE_SECONDS = 2
broker = store.ModelBroker(db, load_model_providers(os.environ['MODEL_BROKER_TEST_PATH'], preview=True))
actor = Authentication(db, preview=True, oauth=None).identify(os.environ['MODEL_BROKER_TEST_TOKEN'])
row, provider = broker.begin(actor, os.environ['MODEL_BROKER_TEST_REQUEST'], 'a private fixture prompt')
async def run():
    async with httpx.AsyncClient(trust_env=False) as client:
        result = await generate(client, provider, 'a private fixture prompt', row['output_token_ceiling'])
        assert result.input_tokens == 11
asyncio.run(run())
os._exit(7)
"""
                run = subprocess.run([sys.executable, "-c", program], timeout=10, env={
                    **os.environ, "MODEL_BROKER_TEST_DSN": settings.dsn, "MODEL_BROKER_TEST_PATH": str(path),
                    "MODEL_BROKER_TEST_TOKEN": credential["token"], "MODEL_BROKER_TEST_REQUEST": request_id,
                })
                assert run.returncode == 7 and len(peer.calls) == 1
                with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as admin:
                    admin.execute("SELECT pg_sleep(2)")
                recovered = success(service.get(f"{REQUESTS}/{request_id}"))
                assert recovered["state"] == "uncertain" and recovered["outcome_code"] == "dispatch_outcome_unrecorded"
                assert success(dispatch(service, request_id))["state"] == "uncertain"
                assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == HELD
                assert reserve(service, "no-retry-available").status_code == 429
                page = success(owner.get(REQUESTS, params={"state": "uncertain"}))
                assert [entry["id"] for entry in page["items"]] == [request_id]
                assert len(peer.calls) == 1


def test_provider_overreport_and_redirect_remain_fail_closed(fixtures):
    first, _, settings, path, _ = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner)
            _, credential = add_agent(owner, "model.generate")
            with client(address, credential["token"]) as service:
                peer.status = 307
                redirect = success(reserve(service, "redirect"), 201)["id"]
                assert success(dispatch(service, redirect))["state"] == "uncertain"
                assert peer.redirected == 0
                peer.status = 200
                peer.response_model = "unexpected-snapshot"
                unpinned = success(reserve(service, "wrong-model"), 201)["id"]
                assert success(dispatch(service, unpinned))["state"] == "uncertain"
                assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == 2 * HELD
                peer.response_model = "vendor-test-model"
                peer.output_tokens = 9
                request_id = success(reserve(service, "overreport"), 201)["id"]
                result = success(dispatch(service, request_id))
                assert result["outcome_code"] == "provider_limits_exceeded"
                assert "output" not in result and result["usage_source"] == "provider_reported"
                assert result["actual_nano_usd"] == 11 * 3 + 9 * 19
                assert reserve(service, "blocked").status_code == 423
                assert success(owner.get(MODELS + "/catalog"))["items"][0]["enabled"] is False
                assert len(peer.calls) == 3


def test_lowered_budget_blocks_dispatch_and_expired_reservation_releases(fixtures):
    first, _, settings, path, _ = fixtures
    peer = ProviderPeer()
    with network_app(peer.app) as origin:
        path.write_text(json.dumps([binding(first["tenant_id"], origin)]), encoding="utf-8")
        with network_app(settings_app(settings, path)) as address, client(address, first["credential"]["token"]) as owner:
            configure(owner, tokens=TOKENS, nano=HELD)
            _, credential = add_agent(owner, "model.generate")
            with client(address, credential["token"]) as service:
                request_id = success(reserve(service), 201)["id"]
                success(owner.put(MODELS + "/budget", json={
                    "expected_revision": 1, "monthly_tokens": TOKENS, "monthly_nano_usd": HELD - 1,
                }))
                assert dispatch(service, request_id).status_code == 429
                assert not peer.calls
                with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as admin:
                    admin.execute(
                        "UPDATE syndra_enterprise.model_requests SET expires_at = clock_timestamp() WHERE id = %s",
                        (request_id,),
                    )
                assert success(service.get(f"{REQUESTS}/{request_id}"))["state"] == "expired"
                assert success(dispatch(service, request_id))["state"] == "expired"
                assert success(reserve(service), 201)["id"] == request_id
                assert success(owner.get(MODELS + "/budget"))["usage"]["held_nano_usd"] == 0
                assert not peer.calls


def test_operator_and_tenant_config_accept_only_pinned_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNDRA_MODEL_TEST_CREDENTIAL", "local-fixture-credential")
    path = tmp_path / "providers.json"
    good = binding("acme", "http://127.0.0.1:16000")
    cases = [
        [good],
        [{**good, "endpoint": "https://example.invalid/v1/chat/completions?secret=1"}],
        [{**good, "endpoint": "https://user@example.invalid/v1/chat/completions"}],
        [{**good, "endpoint": "https://example.invalid/v1/chat/completions#fragment"}],
        [{**good, "endpoint": "https://example.invalid/v1/unpinned"}],
        [{**good, "endpoint": "http://untrusted.invalid/v1/chat/completions"}],
    ]
    for entries in cases:
        path.write_text(json.dumps(entries), encoding="utf-8")
        with pytest.raises(ValueError, match="endpoint"):
            load_model_providers(str(path), preview=False)
    path.write_text(json.dumps([good, {**good, "tenant_id": "different"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="one tenant"):
        load_model_providers(str(path), preview=True)
