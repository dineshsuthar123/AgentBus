from __future__ import annotations

import os
from dataclasses import dataclass

from .auth import OAuthVerifier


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
