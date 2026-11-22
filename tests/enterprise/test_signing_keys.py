from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

jwt = pytest.importorskip("jwt")
pytest.importorskip("httpx")

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from test_control_plane import client, network_app, success, tenants

from agentbus.enterprise.auth import OAuthVerifier
from agentbus.enterprise.jwks import SigningKeys


def _rsa(kid: str):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, {**jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True), "kid": kid, "use": "sig"}


def test_refresh_rotates_keys_and_closes_after_cache_expiry():
    _, old = _rsa("previous")
    _, current = _rsa("current")
    now = [0.0]
    responses = [old]
    requests = []
    unavailable = False
    provider = FastAPI()

    @provider.get("/keys")
    def keys():
        requests.append(True)
        return JSONResponse({"keys": responses}, status_code=503 if unavailable else 200)

    with network_app(provider) as origin:
        resolver = SigningKeys(origin + "/keys", lifetime=10, clock=lambda: now[0])
        with ThreadPoolExecutor(max_workers=8) as pool:
            presented = tuple(pool.map(lambda _: resolver.key("previous"), range(8)))
        assert all(key.key_size == 2048 for key in presented)
        assert len(requests) == 1
        for count in range(10):
            with pytest.raises(jwt.InvalidTokenError):
                resolver.key(f"unconfigured-{count}")
        assert len(requests) == 1

        responses[:] = [current]
        now[0] = 1.0
        resolver.key("current")
        with pytest.raises(jwt.InvalidTokenError):
            resolver.key("previous")
        assert len(requests) == 2

        unavailable = True
        now[0] = 5.0
        resolver.key("current")
        now[0] = 11.0
        with pytest.raises(jwt.InvalidTokenError):
            resolver.key("current")
        assert len(requests) == 3


def test_retrieval_rejects_redirect_and_ambiguous_keys():
    _, jwk = _rsa("named-key")
    provider = FastAPI()
    destination_calls = []

    @provider.get("/redirect")
    def redirect():
        return RedirectResponse("/actual")

    @provider.get("/actual")
    def actual():
        destination_calls.append(True)
        return {"keys": [jwk]}

    @provider.get("/duplicate")
    def duplicates():
        return {"keys": [jwk, jwk]}

    @provider.get("/large")
    def large():
        return {"keys": [jwk], "padding": " " * 65536}

    with network_app(provider) as origin:
        for route in ("redirect", "duplicate", "large"):
            with pytest.raises(jwt.InvalidTokenError):
                SigningKeys(origin + "/" + route).key("named-key")
    assert destination_calls == []


def test_rfc9068_access_token_rejects_unknown_key_and_expired_session():
    private, jwk = _rsa("access")
    provider = FastAPI()

    @provider.get("/keys")
    def keys():
        return {"keys": [jwk]}

    with network_app(provider) as origin:
        verifier = OAuthVerifier(origin, "workloads", origin + "/keys", preview=True)
        now = int(time.time())
        base = {"iss": origin, "aud": "workloads", "sub": "alice", "iat": now, "exp": now + 60, "jti": "example", "client_id": "sdk"}

        def issue(*, header=None, **overrides):
            return jwt.encode(
                {**base, **overrides}, private, algorithm="RS256",
                headers={"typ": "at+jwt", "kid": "access", **(header or {})},
            )

        assert verifier.claims(issue())["sub"] == "alice"
        for token in (
            issue(iat=now - 60, exp=now - 1), issue(exp=str(now + 60)), issue(exp=now + 7200),
            issue(header={"kid": "unconfigured"}), issue(header={"typ": "JWT"}),
        ):
            with pytest.raises(HTTPException) as rejected:
                verifier.claims(token)
            assert rejected.value.status_code == 401

def test_signed_organization_cannot_be_replaced_by_header(tenants):
    (alpha, beta), settings = tenants
    private, jwk = _rsa("access")
    provider = FastAPI()

    @provider.get("/keys")
    def keys():
        return {"keys": [jwk]}

    with network_app(provider) as issuer:
        config = replace(settings, oidc_issuer=issuer, oidc_audience="control", oidc_jwks_url=issuer + "/keys")
        with network_app(config) as api:
            for tenant in (alpha, beta):
                with client(api, tenant["credential"]["token"]) as owner:
                    success(owner.post("/v1/members", json={
                        "id": "same-person", "role": "viewer", "issuer": issuer, "subject": "linked-user",
                    }), 201)
            now = int(time.time())
            claims = {
                "iss": issuer, "aud": "control", "sub": "linked-user", "iat": now, "exp": now + 60,
                "jti": "test-token", "client_id": "test-control", "scope": "syndra:api",
            }
            signed = jwt.encode({**claims, "syndra_org": alpha["tenant_id"]}, private,
                                algorithm="RS256", headers={"typ": "at+jwt", "kid": "access"})
            unbound = jwt.encode(claims, private, algorithm="RS256", headers={"typ": "at+jwt", "kid": "access"})
            with client(api, signed) as alpha_user:
                assert success(alpha_user.get("/v1/me"))["tenant_id"] == alpha["tenant_id"]
                assert alpha_user.get("/v1/me", headers={"X-Syndra-Organization": beta["tenant_id"]}).status_code == 401
            with client(api, unbound) as user:
                assert user.get("/v1/me").status_code == 401
                assert success(user.get("/v1/me", headers={"X-Syndra-Organization": beta["tenant_id"]}))["tenant_id"] == beta["tenant_id"]
