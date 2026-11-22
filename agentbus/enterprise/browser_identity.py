"""Same-origin Studio sessions established through OIDC authorization code and S256 PKCE."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .audit import append_event, lock_organization
from .auth import Principal, token_digest, unauthorized, validate_current
from .db import TENANT_PATTERN
from .jwks import SigningKeys, check_token_lifetime, key_id
from .scopes import bind_resource_scope

_FLOW_PATH = "/v1/browser"
_CALLBACK_PATH = _FLOW_PATH + "/callback"
_FLOW_SECONDS = 300
_SESSION_SECONDS = 1800
_SECRET_PART = r"[A-Za-z0-9_-]{43}"
_FLOW_COOKIE = re.compile(rf"bo1[.]({TENANT_PATTERN})[.]{_SECRET_PART}")
_SESSION_COOKIE = re.compile(rf"bs1[.]({TENANT_PATTERN})[.]{_SECRET_PART}")
_VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")


@dataclass(frozen=True)
class BrowserSettings:
    origin: str
    issuer: str
    client_id: str
    authorization_url: str
    token_url: str
    jwks_url: str
    client_secret: str | None = field(default=None, repr=False)
    keycloak_idp_hint: str | None = None
    preview: bool = False

    def __post_init__(self):
        for name, value in (
            ("origin", self.origin), ("issuer", self.issuer), ("authorization", self.authorization_url),
            ("token", self.token_url), ("JWKS", self.jwks_url),
        ):
            parsed = urlsplit(value)
            if any(parsed_part for parsed_part in (
                parsed.username, parsed.password, parsed.query, parsed.fragment,
            )) or not parsed.hostname or not _VISIBLE_ASCII.fullmatch(value) or "\\" in value:
                raise ValueError(f"Invalid browser OIDC {name} URL")
            private_hosts = {"127.0.0.1", "::1"}
            if name in {"token", "JWKS"}:
                private_hosts.add("identity")
            if parsed.scheme != "https" and not (
                self.preview and parsed.scheme == "http" and parsed.hostname in private_hosts
            ):
                raise ValueError(f"Browser OIDC {name} requires HTTPS")
            if name == "origin" and (parsed.path or self.origin != f"{parsed.scheme}://{parsed.netloc}"):
                raise ValueError("Configure the browser HTTPS origin without a path")
        if not self.client_id or len(self.client_id) > 200 or not _VISIBLE_ASCII.fullmatch(self.client_id):
            raise ValueError("Invalid browser OIDC client ID")
        if self.keycloak_idp_hint and not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", self.keycloak_idp_hint):
            raise ValueError("Invalid configured Keycloak provider alias")

    @property
    def secure(self) -> bool:
        return self.origin.startswith("https://")


class BrowserIdentity:
    def __init__(self, settings: BrowserSettings, db, keys: SigningKeys | None = None):
        self.settings = settings
        self.db = db
        self.jwks = keys if keys is not None else SigningKeys(settings.jwks_url)
        prefix = "__Host-" if settings.secure else ""
        self.flow_path = "/" if settings.secure else _FLOW_PATH
        self.session_path = "/" if settings.secure else "/v1"
        self.flow_cookie = prefix + "syndra_oidc_flow"
        self.session_cookie = prefix + "syndra_browser"

    def bootstrap(self, request: Request) -> tuple[Principal, str] | None:
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        if (origin is not None and origin != self.settings.origin) or site not in (None, "same-origin", "none"):
            raise HTTPException(403, "Browser API requires the Studio origin")
        cookie = request.cookies.get(self.session_cookie, "")
        match = _SESSION_COOKIE.fullmatch(cookie)
        if match is None:
            return None
        tenant = match[1]
        digest = token_digest(cookie)
        with self.db.transaction(tenant) as conn:
            row = conn.execute(
                """
                SELECT p.id,p.role,p.issuer,p.subject FROM oidc_browser_sessions s
                JOIN principals p ON (p.tenant_id,p.id) = (s.tenant_id,s.principal_id)
                JOIN organizations o ON o.id=s.tenant_id
                WHERE s.session_digest=%s AND s.expires_at > clock_timestamp()
                  AND s.issuer=p.issuer AND s.subject=p.subject AND p.enabled AND o.enabled
                  AND p.role <> 'service_agent'
                """,
                (digest,),
            ).fetchone()
            if row is None:
                return None
            actor = bind_resource_scope(conn, Principal(tenant_id=tenant, browser_session_digest=digest, **row))
        csrf = hashlib.sha256(("syndra-browser-csrf-v1:" + cookie).encode("ascii")).hexdigest()
        return actor, csrf

    def authenticate(self, request: Request) -> Principal:
        active = self.bootstrap(request)
        if active is None:
            raise unauthorized()
        actor, expected = active
        supplied = request.headers.get("x-syndra-csrf", "")
        # Browser API calls explicitly opt in, including audited GET export requests.
        if not supplied.isascii() or not hmac.compare_digest(expected, supplied):
            raise HTTPException(403, "Browser request verification failed")
        if request.method not in ("GET", "HEAD") and request.headers.get("origin") != self.settings.origin:
            raise HTTPException(403, "Browser changes require the Studio origin")
        return actor

    def start(self, tenant: str) -> Response:
        if not re.fullmatch(TENANT_PATTERN, tenant):
            return self.failure()
        browser_secret = f"bo1.{tenant}.{secrets.token_urlsafe(32)}"
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        with self.db.transaction(tenant) as conn:
            organization = conn.execute("SELECT enabled FROM organizations WHERE id=%s", (tenant,)).fetchone()
            if not organization or not organization["enabled"]:
                return self.failure()
            conn.execute("DELETE FROM oidc_browser_flows WHERE expires_at <= clock_timestamp()")
            conn.execute(
                """
                INSERT INTO oidc_browser_flows (tenant_id,flow_digest,state_digest,nonce,verifier,expires_at)
                VALUES (%s,%s,%s,%s,%s,clock_timestamp() + make_interval(secs => %s))
                """,
                (tenant, token_digest(browser_secret), token_digest(state), nonce, verifier, _FLOW_SECONDS),
            )
        params = {
            "response_type": "code",
            "client_id": self.settings.client_id,
            "redirect_uri": self.settings.origin + _CALLBACK_PATH,
            "scope": "openid",
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("="),
        }
        if self.settings.keycloak_idp_hint:
            params["kc_idp_hint"] = self.settings.keycloak_idp_hint
        response = self.redirect(self.settings.authorization_url + "?" + urlencode(params))
        response.set_cookie(
            self.flow_cookie, browser_secret, max_age=_FLOW_SECONDS, path=self.flow_path, httponly=True,
            samesite="lax", secure=self.settings.secure,
        )
        return response

    def complete(self, request: Request) -> Response:
        cookie = request.cookies.get(self.flow_cookie, "")
        match = _FLOW_COOKIE.fullmatch(cookie)
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        provider = request.query_params.get("iss")
        if match is None or not re.fullmatch(_SECRET_PART, state):
            return self.failure()
        tenant = match[1]
        with self.db.transaction(tenant) as conn:
            pending = conn.execute(
                """
                DELETE FROM oidc_browser_flows
                WHERE flow_digest=%s AND state_digest=%s AND expires_at > clock_timestamp()
                RETURNING nonce,verifier
                """,
                (token_digest(cookie), token_digest(state)),
            ).fetchone()
        if (
            pending is None or request.query_params.get("error")
            or not 1 <= len(code) <= 4096 or not _VISIBLE_ASCII.fullmatch(code)
            or provider is not None and self.settings.issuer != provider
            or any(len(request.query_params.getlist(key)) > 1 for key in ("state", "iss", "error", "code"))
        ):
            return self.failure()
        proof = self._exchange(code, pending["verifier"], pending["nonce"])
        if proof is None:
            return self.failure()
        subject, expires = proof
        session_cookie = f"bs1.{tenant}.{secrets.token_urlsafe(32)}"
        digest = token_digest(session_cookie)
        previous = request.cookies.get(self.session_cookie, "")
        previous_match = _SESSION_COOKIE.fullmatch(previous)
        with self.db.transaction(tenant) as conn:
            organization = lock_organization(conn, tenant)
            row = conn.execute(
                """
                SELECT id FROM principals WHERE issuer=%s AND subject=%s AND enabled AND role <> 'service_agent'
                """,
                (self.settings.issuer, subject),
            ).fetchone()
            now = time.time()
            expires = min(expires, int(now) + _SESSION_SECONDS)
            if not row or not organization or not organization["enabled"] or expires - now < 1:
                return self.failure()
            conn.execute("DELETE FROM oidc_browser_sessions WHERE expires_at <= clock_timestamp()")
            if previous_match and previous_match[1] == tenant:
                conn.execute("DELETE FROM oidc_browser_sessions WHERE session_digest=%s", (token_digest(previous),))
            conn.execute(
                """
                INSERT INTO oidc_browser_sessions (tenant_id,session_digest,principal_id,issuer,subject,expires_at)
                VALUES (%s,%s,%s,%s,%s,to_timestamp(%s))
                """,
                (tenant, digest, row["id"], self.settings.issuer, subject, expires),
            )
            append_event(conn, tenant, row["id"], "identity.browser_signed_in", row["id"], {})
        if previous_match and previous_match[1] != tenant:
            # Tenant switches revoke the prior session without cross-tenant row access.
            with self.db.transaction(previous_match[1]) as conn:
                conn.execute("DELETE FROM oidc_browser_sessions WHERE session_digest=%s", (token_digest(previous),))
        response = self.redirect(self.settings.origin + "/enterprise/")
        self._clear_flow(response)
        response.set_cookie(
            self.session_cookie, session_cookie, max_age=max(0, int(expires - time.time())), path=self.session_path,
            httponly=True, samesite="lax", secure=self.settings.secure,
        )
        return response

    def revoke(self, actor: Principal) -> Response:
        with self.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            conn.execute(
                "DELETE FROM oidc_browser_sessions WHERE session_digest=%s",
                (actor.browser_session_digest,),
            )
            append_event(conn, actor.tenant_id, actor.id, "identity.browser_signed_out", actor.id, {})
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        response.delete_cookie(
            self.session_cookie, path=self.session_path, secure=self.settings.secure, httponly=True, samesite="lax",
        )
        return response

    def _exchange(self, code: str, verifier: str, nonce: str) -> tuple[str, int] | None:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": self.settings.origin + _CALLBACK_PATH,
        }
        auth = None
        if self.settings.client_secret:
            auth = (self.settings.client_id, self.settings.client_secret)
        else:
            data["client_id"] = self.settings.client_id
        try:
            payload = bytearray()
            deadline = time.monotonic() + 5
            with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as http:
                with http.stream(
                    "POST", self.settings.token_url, data=data, auth=auth,
                    headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                ) as response:
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity") != "identity":
                        return None
                    if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
                        return None
                    for chunk in response.iter_raw():
                        if len(payload) + len(chunk) > 256 * 1024 or time.monotonic() > deadline:
                            return None
                        payload.extend(chunk)
            document = json.loads(payload)
            token = document.get("id_token") if isinstance(document, dict) else None
            if not isinstance(token, str) or not token.isascii() or len(token) > 16384:
                return None
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or header.get("typ", "JWT") != "JWT" or "crit" in header:
                return None
            if not key_id(header.get("kid")):
                return None
            key = self.jwks.key(header["kid"])
            claims = jwt.decode(
                token, key, algorithms=["RS256"], issuer=self.settings.issuer, audience=self.settings.client_id,
                options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
            )
            check_token_lifetime(claims)
            azp = claims.get("azp")
            audiences = claims["aud"]
            if (isinstance(audiences, list) and len(audiences) != 1 or azp is not None) and azp != self.settings.client_id:
                return None
            claim_nonce = claims["nonce"]
            subject = claims["sub"]
            if (
                not isinstance(claim_nonce, str) or not claim_nonce.isascii()
                or not hmac.compare_digest(claim_nonce, nonce)
                or not isinstance(subject, str) or not 1 <= len(subject) <= 500
            ):
                return None
            return subject, claims["exp"]
        except (httpx.HTTPError, jwt.PyJWTError, UnicodeError, ValueError, TypeError, RecursionError, OSError, OverflowError):
            return None

    @staticmethod
    def redirect(destination: str) -> RedirectResponse:
        return RedirectResponse(destination, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    def _clear_flow(self, response: Response) -> None:
        response.delete_cookie(self.flow_cookie, path=self.flow_path, secure=self.settings.secure, httponly=True, samesite="lax")

    def failure(self) -> Response:
        response = self.redirect(self.settings.origin + "/enterprise/?sign_in=failed")
        self._clear_flow(response)
        return response


def install_browser_identity(app: FastAPI, settings, db) -> None:
    config = settings.browser()
    oauth = getattr(getattr(app.state, "auth", None), "oauth", None)
    shared = oauth.jwks if config is not None and oauth is not None and oauth.jwks.url == config.jwks_url else None
    identity = BrowserIdentity(config, db, shared) if config is not None else None
    app.state.browser_identity = identity
    router = APIRouter(prefix=_FLOW_PATH, tags=["Browser identity"])

    @router.get("/session")
    def session(request: Request):
        active = identity.bootstrap(request) if identity else None
        response = {"oidc_enabled": identity is not None, "preview_token_allowed": settings.preview, "session": None}
        if active:
            response["session"] = {"principal": active[0].public(), "csrf_token": active[1]}
        return JSONResponse(response, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @router.get("/login")
    def login(organization: str = ""):
        if identity is None:
            raise HTTPException(404, "Browser sign-in is unavailable")
        return identity.start(organization)

    @router.get("/callback")
    def callback(request: Request):
        if identity is None:
            raise HTTPException(404, "Browser sign-in is unavailable")
        return identity.complete(request)

    @router.post("/logout", status_code=204)
    def logout(request: Request):
        if identity is None:
            raise HTTPException(404, "Browser sign-in is unavailable")
        return identity.revoke(identity.authenticate(request))

    app.include_router(router)
