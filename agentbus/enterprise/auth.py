from __future__ import annotations

import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import uuid4

import jwt
from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPBearer

from .admission import identify_tenant, refusal_headers
from .db import TENANT_PATTERN
from .jwks import SigningKeys, check_token_lifetime, key_id
from .telemetry import measure_phase

ROLES = (
    "owner", "admin", "security_admin", "policy_admin", "developer",
    "operator", "approver", "auditor", "viewer", "service_agent",
)
IDENTIFIER_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
OPAQUE_PATTERN = rf"se1[.]({TENANT_PATTERN})[.][A-Za-z0-9_-]{{43}}"


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    id: str
    role: str
    agent_id: str | None = None
    credential_id: str | None = None
    issuer: str | None = None
    subject: str | None = None
    scopes: frozenset[str] = frozenset()
    expires_at: int | None = None
    browser_session_digest: str | None = None

    def require(self, *roles: str) -> None:
        if self.role not in roles:
            raise HTTPException(403, "Insufficient organization permissions")

    def public(self) -> dict:
        return {
            "tenant_id": self.tenant_id, "id": self.id, "role": self.role,
            "agent_id": self.agent_id,
        }


def unauthorized() -> HTTPException:
    return HTTPException(401, "A valid Syndra access token is required", headers={"WWW-Authenticate": "Bearer"})


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def revoke_human_credentials(conn, principal_id: str) -> None:
    for table in ("credentials", "scim_credentials"):
        conn.execute(
            f"UPDATE {table} SET revoked_at = clock_timestamp() WHERE principal_id = %s AND revoked_at IS NULL",
            (principal_id,),
        )


def new_credential(conn, tenant_id: str, principal_id: str, agent_id: str | None, ttl: int) -> dict:
    token = f"se1.{tenant_id}.{secrets.token_urlsafe(32)}"
    credential_id = uuid4().hex
    row = conn.execute(
        """
        INSERT INTO credentials (tenant_id,id,principal_id,agent_id,token_digest,expires_at)
        VALUES (%s,%s,%s,%s,%s,clock_timestamp() + make_interval(secs => %s))
        RETURNING expires_at
        """,
        (tenant_id, credential_id, principal_id, agent_id, token_digest(token), ttl),
    ).fetchone()
    return {"id": credential_id, "token": token, **row}


class OAuthVerifier:
    def __init__(self, issuer: str, audience: str, jwks_url: str, *, preview: bool):
        for url in (issuer, jwks_url):
            parsed = urlsplit(url)
            protocols = ("https", "http") if preview else ("https",)
            if parsed.scheme not in protocols or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                raise ValueError("OAuth issuer and JWKS must use trusted URLs")
        if not audience:
            raise ValueError("OAuth audience is required")
        self.issuer = issuer
        self.audience = audience
        self.jwks = SigningKeys(jwks_url)

    def claims(self, token: str, *, audience: str | None = None) -> dict:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("typ") not in ("at+jwt", "application/at+jwt") or header.get("alg") != "RS256" or "crit" in header:
                raise unauthorized()
            if not key_id(header.get("kid")):
                raise unauthorized()
            key = self.jwks.key(header["kid"])
            claims = jwt.decode(
                token, key, algorithms=["RS256"], issuer=self.issuer,
                audience=audience or self.audience,
                options={"require": ["iss", "aud", "sub", "exp", "iat", "jti", "client_id"]},
            )
            if any(not isinstance(claims[key], str) or not 1 <= len(claims[key]) <= 500 for key in ("sub", "jti", "client_id")):
                raise unauthorized()
            check_token_lifetime(claims)
            return claims
        except (jwt.PyJWTError, TypeError, ValueError, OSError, RecursionError, OverflowError):
            raise unauthorized() from None


class Authentication:
    def __init__(self, db, *, preview: bool, oauth: OAuthVerifier | None = None):
        self.db = db
        self.preview = preview
        self.oauth = oauth

    @measure_phase("identity.credential_validation")
    def identify(
        self, token: str, *, organization: str | None = None, audience: str | None = None,
    ) -> Principal:
        if not token.isascii() or not 1 <= len(token) <= 16384:
            raise unauthorized()
        opaque = re.fullmatch(OPAQUE_PATTERN, token)
        if opaque and audience is None:
            tenant = opaque[1]
            if organization is not None and organization != tenant:
                raise unauthorized()
            with self.db.transaction(tenant) as conn:
                row = conn.execute(
                    """
                    SELECT p.id,p.role,c.id AS credential_id,c.agent_id
                    FROM credentials c JOIN principals p ON (p.tenant_id,p.id) = (c.tenant_id,c.principal_id)
                    JOIN organizations o ON o.id = c.tenant_id
                    LEFT JOIN agents a ON (a.tenant_id,a.id) = (c.tenant_id,c.agent_id)
                    WHERE c.token_digest = %s AND c.revoked_at IS NULL
                      AND c.expires_at > clock_timestamp() AND p.enabled AND o.enabled
                      AND ((c.agent_id IS NULL AND p.role <> 'service_agent' AND %s)
                           OR (c.agent_id IS NOT NULL AND a.enabled AND p.role = 'service_agent'))
                    """,
                    (token_digest(token), self.preview),
                ).fetchone()
            if row is not None:
                return Principal(tenant_id=tenant, **row)
        elif self.oauth and not opaque:
            claims = self.oauth.claims(token, audience=audience)
            signed_organization = claims.get("syndra_org")
            if organization is not None and signed_organization is not None and organization != signed_organization:
                raise unauthorized()
            tenant = organization if organization is not None else signed_organization
            if not isinstance(tenant, str) or not re.fullmatch(TENANT_PATTERN, tenant):
                raise unauthorized()
            scope_string = claims.get("scope", "")
            if not isinstance(scope_string, str):
                raise unauthorized()
            scopes = frozenset(scope_string.split())
            if ("mcp" if audience else "syndra:api") not in scopes:
                raise unauthorized()
            with self.db.transaction(tenant) as conn:
                row = conn.execute(
                    """
                    SELECT p.id,p.role,p.issuer,p.subject,c.agent_id FROM principals p
                    JOIN organizations o ON o.id=p.tenant_id
                    LEFT JOIN oidc_workloads c ON (c.tenant_id,c.principal_id) = (p.tenant_id,p.id)
                    LEFT JOIN agents a ON (a.tenant_id,a.id) = (c.tenant_id,c.agent_id)
                    WHERE p.issuer = %s AND p.subject = %s AND p.enabled AND o.enabled
                      AND ((p.role <> 'service_agent' AND c.agent_id IS NULL)
                           OR (p.role = 'service_agent' AND a.enabled))
                    """,
                    (self.oauth.issuer, claims["sub"]),
                ).fetchone()
            if row is not None:
                return Principal(tenant_id=tenant, scopes=scopes, expires_at=int(claims['exp']), **row)
        raise unauthorized()


def bearer(request: Request) -> str:
    value = request.headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise unauthorized()
    return token


def require_principal(request: Request, _documented_scheme=Security(HTTPBearer(auto_error=False))) -> Principal:
    browser = getattr(request.app.state, "browser_identity", None)
    if "authorization" not in request.headers and browser is not None and request.url.path.startswith("/v1/"):
        principal = browser.authenticate(request)
    else:
        principal = request.app.state.auth.identify(bearer(request), organization=request.headers.get("x-syndra-organization"))
    refusal = identify_tenant(request.scope, principal.tenant_id)
    if refusal is not None:
        raise HTTPException(429, "Enterprise admission limit reached", headers=refusal_headers(refusal))
    return principal


def validate_current(conn, principal: Principal) -> None:
    if principal.expires_at is not None and principal.expires_at <= time.time():
        raise unauthorized()
    row = conn.execute(
        """
        SELECT p.enabled, p.role, p.issuer, p.subject, o.enabled AS organization_enabled
        FROM principals p JOIN organizations o ON o.id = p.tenant_id
        WHERE p.id = %s
        """,
        (principal.id,),
    ).fetchone()
    if row is None or not row["enabled"] or not row["organization_enabled"] or row["role"] != principal.role:
        raise unauthorized()
    if principal.browser_session_digest and not conn.execute(
        """
        SELECT 1 FROM oidc_browser_sessions
        WHERE session_digest=%s AND principal_id=%s AND issuer=%s AND subject=%s
          AND expires_at > clock_timestamp()
        """,
        (principal.browser_session_digest, principal.id, principal.issuer, principal.subject),
    ).fetchone():
        raise unauthorized()
    if principal.credential_id:
        credential = conn.execute(
            """
            SELECT agent_id FROM credentials
            WHERE id = %s AND principal_id = %s AND revoked_at IS NULL AND expires_at > clock_timestamp()
            """,
            (principal.credential_id, principal.id),
        ).fetchone()
        if credential is None or credential["agent_id"] != principal.agent_id:
            raise unauthorized()
    else:
        if (row["issuer"], row["subject"]) != (principal.issuer, principal.subject):
            raise unauthorized()
        if principal.agent_id and not conn.execute(
            "SELECT 1 FROM oidc_workloads WHERE principal_id = %s AND agent_id = %s",
            (principal.id, principal.agent_id),
        ).fetchone():
            raise unauthorized()
    if principal.agent_id and not conn.execute(
        "SELECT 1 FROM agents WHERE id = %s AND enabled", (principal.agent_id,),
    ).fetchone():
        raise unauthorized()

    from .scopes import validate_scope_current

    validate_scope_current(conn, principal)
