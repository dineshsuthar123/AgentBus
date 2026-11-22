from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
jwt = pytest.importorskip("jwt")
pytest.importorskip("httpx")
pytest.importorskip("opentelemetry")

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from test_control_plane import network_app, success, tenants

from agentbus.enterprise.app import create_app
from agentbus.enterprise.browser_identity import BrowserSettings, install_browser_identity


def test_browser_https_settings_require_explicit_trusted_profile():
    options = {
        "origin": "https://studio.example.test",
        "issuer": "https://identity.example.test",
        "client_id": "studio",
        "authorization_url": "https://identity.example.test/auth",
        "token_url": "https://identity.example.test/token",
        "jwks_url": "https://identity.example.test/jwks",
        "client_secret": "fixture-confidential-secret",
    }
    settings = BrowserSettings(**options)
    assert settings.secure
    assert options["client_secret"] not in repr(settings)
    for field, value in (
        ("origin", "https://studio.example.test/not-an-origin"),
        ("origin", "http://127.0.0.1:17880"),
        ("token_url", "http://identity:8080/token"),
        ("jwks_url", "https://identity.example.test/jwks?unrequested=1"),
    ):
        with pytest.raises(ValueError):
            BrowserSettings(**{**options, field: value})


def test_browser_code_flow_binds_membership_and_revokes_on_deprovision(tenants, tmp_path):
    (alpha, beta), base = tenants
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": "browser-fixture"}
    identity = FastAPI()
    calls = []
    token_expiries = {}
    allowed_subject = "browser-fixture-subject"
    signed_issuer = None

    @identity.get("/jwks")
    def jwks():
        return {"keys": [public_jwk]}

    @identity.post("/token")
    async def exchange(request: Request):
        form = parse_qs((await request.body()).decode("ascii"))
        calls.append(form)
        flow = flows.pop(form["code"][0])
        challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"][0].encode()).digest()).decode().rstrip("=")
        assert challenge == flow["code_challenge"][0]
        assert form["redirect_uri"] == [origin + "/v1/browser/callback"]
        assert form["client_id"] == ["fixture-studio"]
        now = int(time.time())
        expiry = now + 120 if form["code"][0] != "expired" else now - 1
        token_expiries[form["code"][0]] = expiry
        return {"id_token": jwt.encode({
            "iss": signed_issuer, "aud": "fixture-studio", "sub": allowed_subject,
            "iat": now - 10, "exp": expiry, "nonce": flow["nonce"][0],
        }, key, algorithm="RS256", headers={"kid": "browser-fixture"})}

    origin = "https://studio.example.test"
    flows: dict[str, dict] = {}
    catalog = tmp_path / "connectors.json"
    catalog.write_text(json.dumps([{
        "tenant": alpha["tenant_id"], "name": "preview-peer", "revision": "1",
        "endpoint": "http://127.0.0.1:8090/mcp", "allow_private": True, "allow_development_http": True,
        "tools": [{"name": "read", "risk": "read_only", "revision": "1"}],
    }]), encoding="utf-8")
    with network_app(identity) as issuer:
        signed_issuer = issuer
        configuration = replace(
            base, oidc_issuer=issuer, oidc_audience="api", oidc_jwks_url=issuer + "/jwks",
            mcp_connectors=str(catalog), browser_origin=origin, browser_client_id="fixture-studio",
            browser_authorization_url=issuer + "/auth", browser_token_url=issuer + "/token",
        )
        app = create_app(configuration)
        # This supports the same router in tests and the standalone service factory.
        if not hasattr(app.state, "browser_identity"):
            install_browser_identity(app, configuration, app.state.db)
        assert app.state.browser_identity.jwks is app.state.auth.oauth.jwks
        with TestClient(app, base_url=origin) as browser:
            owner = {"Authorization": f"Bearer {alpha['credential']['token']}"}
            success(browser.post("/v1/members", headers=owner, json={
                "id": "browser-member", "role": "operator", "issuer": issuer, "subject": allowed_subject,
            }), 201)

            def begin(tenant: str, code: str):
                start = browser.get(
                    "/v1/browser/login", params={"organization": tenant},
                    follow_redirects=False,
                )
                assert start.status_code == 303
                cookie = start.headers["set-cookie"].lower()
                assert all(word in cookie for word in ("__host-", "secure", "httponly", "samesite=lax", "path=/"))
                flow = parse_qs(urlsplit(start.headers["location"]).query)
                assert flow["code_challenge_method"] == ["S256"]
                assert "code_verifier" not in flow
                flows[code] = flow
                return {"code": code, "state": flow["state"][0], "iss": issuer}

            proof = begin(alpha["tenant_id"], "unused-by-other-browser")
            other = TestClient(app, base_url=origin)
            try:
                result = other.get("/v1/browser/callback", params=proof, follow_redirects=False)
                assert result.headers["location"].endswith("?sign_in=failed")
                assert not calls
            finally:
                other.close()
            malicious = browser.get(
                "/v1/browser/callback", params={**proof, "state": "a" * 43}, follow_redirects=False,
            )
            assert malicious.headers["location"].endswith("?sign_in=failed")
            assert not calls

            proof = begin(beta["tenant_id"], "unbound-in-selected-tenant")
            result = browser.get("/v1/browser/callback", params=proof, follow_redirects=False)
            assert result.headers["location"].endswith("?sign_in=failed")
            assert success(browser.get("/v1/browser/session"))["session"] is None

            proof = begin(alpha["tenant_id"], "accept-once")
            result = browser.get("/v1/browser/callback", params=proof, follow_redirects=False)
            assert result.headers["location"] == origin + "/enterprise/"
            assert "oidc" not in result.headers["location"]
            assert result.headers["referrer-policy"] == "no-referrer"
            with app.state.db.transaction(alpha["tenant_id"]) as conn:
                assert conn.execute(
                    "SELECT extract(epoch from expires_at)::bigint AS expiry FROM oidc_browser_sessions "
                    "WHERE principal_id='browser-member'"
                ).fetchone()["expiry"] == token_expiries["accept-once"]
            session = success(browser.get("/v1/browser/session"))["session"]
            csrf = {"X-Syndra-CSRF": session["csrf_token"]}
            assert session["principal"]["id"] == "browser-member"
            assert success(browser.get("/v1/me", headers=csrf))["tenant_id"] == alpha["tenant_id"]
            assert browser.get("/v1/me").status_code == 403
            assert browser.get("/v1/me", headers={**csrf, "Authorization": "Bearer invalid"}).status_code == 401
            assert browser.get("/v1/browser/session", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
            assert browser.post("/v1/browser/logout", headers={**csrf, "Origin": "https://other.example.test"}).status_code == 403

            replay = browser.get("/v1/browser/callback", params=proof, follow_redirects=False)
            assert replay.headers["location"].endswith("?sign_in=failed")
            assert len(calls) == 2
            success(browser.post("/v1/browser/logout", headers={**csrf, "Origin": origin}), 204)
            assert browser.get("/v1/me", headers=csrf).status_code == 401

            proof = begin(alpha["tenant_id"], "deprovision")
            assert browser.get("/v1/browser/callback", params=proof, follow_redirects=False).headers["location"] == origin + "/enterprise/"
            session = success(browser.get("/v1/browser/session"))["session"]
            csrf = {"X-Syndra-CSRF": session["csrf_token"]}
            success(browser.delete("/v1/members/browser-member", headers=owner), 204)
            with app.state.db.transaction(alpha["tenant_id"]) as conn:
                assert conn.execute(
                    "SELECT count(*) AS count FROM oidc_browser_sessions WHERE principal_id='browser-member'"
                ).fetchone()["count"] == 0
                conn.execute("UPDATE principals SET enabled=true WHERE id='browser-member'")
            assert browser.get("/v1/me", headers=csrf).status_code == 401

            proof = begin(alpha["tenant_id"], "expired")
            result = browser.get("/v1/browser/callback", params=proof, follow_redirects=False)
            assert result.headers["location"].endswith("?sign_in=failed")
            assert success(browser.get("/v1/browser/session"))["session"] is None
