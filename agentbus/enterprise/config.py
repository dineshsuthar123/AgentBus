from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .admission import AdmissionSettings
from .auth import OAuthVerifier

if TYPE_CHECKING:
    from .browser_identity import BrowserSettings


@dataclass(frozen=True)
class Settings:
    dsn: str
    preview: bool = False
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    observers: str | None = None
    mcp_connectors: str | None = None
    mcp_public_base_url: str | None = None
    browser_origin: str | None = None
    browser_client_id: str | None = None
    browser_client_secret: str | None = field(default=None, repr=False)
    browser_authorization_url: str | None = None
    browser_token_url: str | None = None
    browser_keycloak_idp_hint: str | None = None
    a2a_public_endpoint: str | None = None
    effect_connectors: str | None = None
    model_providers: str | None = None
    stripe_sandbox_destinations: str | None = None
    admission: AdmissionSettings = field(default_factory=AdmissionSettings)

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            dsn=os.environ["SYNDRA_ENTERPRISE_DSN"],
            preview=os.getenv("SYNDRA_ENTERPRISE_PREVIEW") == "1",
            oidc_issuer=os.getenv("SYNDRA_ENTERPRISE_OIDC_ISSUER"),
            oidc_audience=os.getenv("SYNDRA_ENTERPRISE_OIDC_AUDIENCE"),
            oidc_jwks_url=os.getenv("SYNDRA_ENTERPRISE_OIDC_JWKS_URL"),
            observers=os.getenv("SYNDRA_ENTERPRISE_OBSERVERS"),
            mcp_connectors=os.getenv("SYNDRA_ENTERPRISE_MCP_CONNECTORS"),
            mcp_public_base_url=os.getenv("SYNDRA_ENTERPRISE_MCP_PUBLIC_BASE_URL"),
            browser_origin=os.getenv("SYNDRA_ENTERPRISE_BROWSER_ORIGIN"),
            browser_client_id=os.getenv("SYNDRA_ENTERPRISE_BROWSER_CLIENT_ID"),
            browser_client_secret=os.getenv("SYNDRA_ENTERPRISE_BROWSER_CLIENT_SECRET"),
            browser_authorization_url=os.getenv("SYNDRA_ENTERPRISE_BROWSER_AUTHORIZATION_URL"),
            browser_token_url=os.getenv("SYNDRA_ENTERPRISE_BROWSER_TOKEN_URL"),
            browser_keycloak_idp_hint=os.getenv("SYNDRA_ENTERPRISE_BROWSER_KEYCLOAK_IDP_HINT"),
            a2a_public_endpoint=os.getenv("SYNDRA_ENTERPRISE_A2A_PUBLIC_ENDPOINT"),
            effect_connectors=os.getenv("SYNDRA_ENTERPRISE_EFFECT_CONNECTORS"),
            model_providers=os.getenv("SYNDRA_ENTERPRISE_MODEL_PROVIDERS"),
            stripe_sandbox_destinations=os.getenv("SYNDRA_ENTERPRISE_STRIPE_SANDBOX_DESTINATIONS"),
            admission=AdmissionSettings.from_env(),
        )

    def oauth(self) -> OAuthVerifier | None:
        values = (self.oidc_issuer, self.oidc_audience, self.oidc_jwks_url)
        if all(values):
            return OAuthVerifier(*values, preview=self.preview)
        if any(values):
            raise ValueError("OAuth requires issuer, audience and trusted JWKS URL")
        if not self.preview:
            raise ValueError("A trusted OAuth issuer is required outside developer preview")
        return None

    def browser(self) -> BrowserSettings | None:
        requested = (
            self.browser_origin, self.browser_client_id, self.browser_authorization_url, self.browser_token_url,
            self.browser_client_secret, self.browser_keycloak_idp_hint,
        )
        if not any(requested):
            return None
        if not all((*requested[:4], self.oidc_issuer, self.oidc_jwks_url)):
            raise ValueError("Browser OIDC requires an origin, client ID, authorization URL, token URL, issuer and JWKS URL")
        from .browser_identity import BrowserSettings

        return BrowserSettings(
            origin=self.browser_origin, issuer=self.oidc_issuer, client_id=self.browser_client_id,
            authorization_url=self.browser_authorization_url, token_url=self.browser_token_url,
            jwks_url=self.oidc_jwks_url, client_secret=self.browser_client_secret,
            keycloak_idp_hint=self.browser_keycloak_idp_hint, preview=self.preview,
        )
