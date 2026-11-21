"""Exercise Chromium and a disposable loopback Keycloak realm against the browser APIs."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import psycopg
from psycopg.rows import dict_row

from agentbus.enterprise.__main__ import bootstrap
from agentbus.enterprise.db import migrate

REALM = "syndra-preview"
CLUSTER_USER = "browser-fixture"
UPSTREAM_REALM = "syndra-saml-acceptance"
NAME_FORMAT = "urn:oasis:names:tc:SAML:1.1:nameid-format:unspecified"


def _local_origin(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None or (
        parsed.path or parsed.username or parsed.password or parsed.fragment or parsed.query
    ):
        raise ValueError("Use an explicit numeric loopback origin for acceptance")
    return value


def _post(http, path: str, document: dict) -> httpx.Response:
    response = http.post(path, json=document)
    response.raise_for_status()
    return response


def _user(http, realm: str, username: str, password: str) -> str:
    response = _post(http, f"/admin/realms/{realm}/users", {
        "username": username, "enabled": True, "email": f"{username}@example.test", "emailVerified": True,
        "firstName": "Syndra", "lastName": "Fixture",
        "credentials": [{"type": "password", "value": password, "temporary": False}],
    })
    return response.headers["location"].rpartition("/")[2]


def _local_saml(http, issuer: str, username: str, password: str, browser_subject: str):
    root = "/admin/realms"
    if http.get(f"{root}/{UPSTREAM_REALM}").status_code == 404:
        _post(http, root, {"realm": UPSTREAM_REALM, "enabled": True, "registrationAllowed": False, "sslRequired": "none"})
    upstream_entity = issuer.partition("/realms/")[0] + f"/realms/{UPSTREAM_REALM}"
    upstream_saml = f"{upstream_entity}/protocol/saml"
    callback = issuer + "/broker/corporate/endpoint"
    document = http.get(upstream_saml + "/descriptor")
    document.raise_for_status()
    xml = ElementTree.fromstring(document.content)
    cert = xml.find(".//{http://www.w3.org/2000/09/xmldsig#}X509Certificate")
    if cert is None or not cert.text:
        raise RuntimeError("Disposable upstream realm did not expose a signing certificate")

    # Signed responses and assertions are mandatory. The fixture trust anchor is explicitly pinned.
    base = f"{root}/{REALM}/identity-provider/instances"
    if http.get(base + "/corporate").status_code == 404:
        _post(http, base, {
            "alias": "corporate", "displayName": "Corporate SAML", "providerId": "saml",
            "enabled": True, "trustEmail": False, "storeToken": False,
            "config": {
                "entityId": issuer, "idpEntityId": upstream_entity,
                "singleSignOnServiceUrl": upstream_saml,
                "nameIDPolicyFormat": NAME_FORMAT, "principalType": "SUBJECT",
                "postBindingResponse": "true", "postBindingAuthnRequest": "false",
                "validateSignature": "true", "wantAssertionsSigned": "true",
                "signingCertificate": "".join(cert.text.split()),
            },
        })
    clients = f"{root}/{UPSTREAM_REALM}/clients"
    existing = http.get(clients, params={"clientId": issuer})
    existing.raise_for_status()
    if not existing.json():
        _post(http, clients, {
            "clientId": issuer, "protocol": "saml", "enabled": True,
            "redirectUris": [callback], "adminUrl": callback,
            "attributes": {
                "saml.server.signature": "true", "saml.assertion.signature": "true",
                "saml.client.signature": "false", "saml.force.post.binding": "true",
                "saml_name_id_format": "username", "saml_force_name_id_format": "true",
                "saml_assertion_consumer_url_post": callback,
            },
        })
    _user(http, UPSTREAM_REALM, username, password)
    _post(http, f"{root}/{REALM}/users/{browser_subject}/federated-identity/corporate", {
        "identityProvider": "corporate", "userId": username, "userName": username,
    })


def _fixture(args, studio: str, identity: str) -> dict:
    realm = f"{identity}/realms/{REALM}"
    tenant = f"oidc-{uuid4().hex[:12]}"
    subject_user = f"{CLUSTER_USER}-{uuid4().hex[:8]}"
    fixture_passphrase = secrets.token_urlsafe(24)
    with httpx.Client(base_url=identity, timeout=10, trust_env=False) as http:
        reply = http.post("/realms/master/protocol/openid-connect/token", data={
            "grant_type": "password", "client_id": "admin-cli",
            "username": os.environ["SYNDRA_IDENTITY_TEST_ADMIN"],
            "password": os.environ["SYNDRA_IDENTITY_TEST_ADMIN_PASSWORD"],
        })
        reply.raise_for_status()
        http.headers["Authorization"] = "Bearer " + reply.json()["access_token"]
        endpoint = f"/admin/realms/{REALM}/clients"
        clients = http.get(endpoint, params={"clientId": "syndra-preview"})
        clients.raise_for_status()
        studio_client, = clients.json()
        updated = http.put(f"{endpoint}/{studio_client['id']}", json={
            **studio_client, "redirectUris": [studio + "/v1/browser/callback"],
        })
        updated.raise_for_status()

        # The upstream SAML password exists only in the upstream realm.
        browser_subject = _user(http, REALM, subject_user, secrets.token_urlsafe(24) if args.saml else fixture_passphrase)
        if args.saml:
            _local_saml(http, realm, subject_user, fixture_passphrase, browser_subject)

    admin_dsn = os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]
    migrate(admin_dsn)
    with psycopg.connect(admin_dsn, row_factory=dict_row) as conn:
        bootstrap(conn, tenant, tenant, "acceptance-owner", 3600)
        conn.execute("SET LOCAL search_path = syndra_enterprise, pg_catalog")
        conn.execute(
            "INSERT INTO principals(tenant_id,id,role,issuer,subject) VALUES(%s,%s,'operator',%s,%s)",
            (tenant, "browser-member", realm, browser_subject),
        )
    return {
        "SYNDRA_IDENTITY_TEST_STUDIO_ORIGIN": studio, "SYNDRA_IDENTITY_TEST_ISSUER": realm,
        "SYNDRA_IDENTITY_TEST_TENANT": tenant, "SYNDRA_IDENTITY_TEST_USER": subject_user,
        "SYNDRA_IDENTITY_TEST_PASSWORD": fixture_passphrase, "SYNDRA_IDENTITY_TEST_SAML_REALM": UPSTREAM_REALM if args.saml else "",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio", default="http://127.0.0.1:17880")
    parser.add_argument("--identity", default="http://127.0.0.1:17890")
    parser.add_argument("--saml", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    studio, identity = _local_origin(args.studio), _local_origin(args.identity)
    start = time.monotonic()
    fixture = _fixture(args, studio, identity)
    # Chromium needs only the scoped, synthetic user's credentials.
    env = {key: value for key, value in os.environ.items() if "SYNDRA_IDENTITY_TEST_ADMIN" not in key
           and key != "SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"}
    command = ["node", str(Path(__file__).resolve().parents[1] / "studio/scripts/enterprise-identity-smoke.mjs")]
    finished = subprocess.run(command, env={**env, **fixture}, capture_output=True, text=True, timeout=60)
    if finished.returncode:
        # Playwright can include form values and response URLs in its failure logs.
        raise SystemExit("The browser identity journey failed before completion")
    root = Path(__file__).resolve().parents[1]
    source = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=root, text=True).strip()
    evidence = {**json.loads(finished.stdout), "seconds": round(time.monotonic() - start, 3), "source_commit": source}
    print(json.dumps(evidence, indent=2))
    if args.output:
        args.output.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
