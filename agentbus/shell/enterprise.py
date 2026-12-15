"""Human Enterprise sessions. Only fixed, advertised /v1 operations are reachable."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .transport import ShellConnectionError, Transport, segment


@dataclass(frozen=True)
class EnterpriseProfile:
    server: str
    tenant: str
    project: str
    environment: str

    def __post_init__(self) -> None:
        endpoint = urlsplit(self.server)
        if (
            not re.fullmatch(
                r"https://(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::\d{1,5})?/?",
                self.server,
                re.ASCII,
            )
            or not endpoint.hostname
            or endpoint.port == 0
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", self.tenant)
            or any(
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name)
                for name in (self.project, self.environment)
            )
        ):
            raise ValueError(
                "Specify an HTTPS origin, organization, project and environment."
            )


class EnterpriseIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    tenant_id: str
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    role: str = Field(pattern=r"^[a-z_]{1,64}$")
    agent_id: str | None


_READS = {
    "agents": "/v1/agents",
    "agent": "/v1/agents/{agent_id}",
    "policies": "/v1/policies",
    "actions": "/v1/actions",
    "action": "/v1/actions/{action_id}",
    "receipt": "/v1/actions/{action_id}/receipt",
    "workflows": "/v1/runtime/workflow-runs",
    "workflow": "/v1/runtime/workflow-runs/{run_id}",
    "definitions": "/v1/runtime/workflow-definitions",
    "connectors": "/v1/effect-connectors",
    "gateway": "/v1/gateway/connectors",
    "budgets": "/v1/dispatch-budgets",
    "usage": "/v1/usage",
    "audit": "/v1/audit",
    "siem": "/v1/security/siem/collectors",
    "incidents": "/v1/security/incidents",
    "alerts": "/v1/security/alerts",
    "billing": "/v1/billing",
    "lockdown": "/v1/security/lockdown",
    "observability": "/v1/observability/summary",
    "evidence": "/v1/compliance/evidence",
}
_APPROVAL = "/v1/actions/{action_id}/approvals"
_PAGES = {"agents", "actions", "policies", "audit", "workflows", "definitions"}


class EnterpriseClient:
    def __init__(self, profile: EnterpriseProfile, bearer: str):
        # Reject a daemon's opaque local credential *before* opening a socket.
        # Enterprise verifies the issuer, audience, signature and current roles.
        jwt = re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", bearer)
        if (
            not jwt
            or len(bearer) > 16384
            or (
                bearer.startswith("se1.")
                and not re.fullmatch(
                    rf"se1\.{re.escape(profile.tenant)}\.[A-Za-z0-9_-]{{43}}", bearer
                )
            )
        ):
            raise ValueError("Supply a dedicated human Enterprise access token.")
        self._profile = profile
        origin = urlsplit(profile.server)
        if not origin.hostname:
            raise ValueError("Enterprise hostname is required.")
        self._transport = Transport(
            origin.hostname, origin.port or 443, bearer, tenant=profile.tenant
        )
        self._identity: EnterpriseIdentity | None = None
        self._operations: set[str] = set()
        self._mutation_lock = threading.Lock()
        self.stale = True

    @property
    def profile(self) -> EnterpriseProfile:
        return self._profile

    @property
    def identity(self) -> EnterpriseIdentity:
        if self.stale or self._identity is None:
            raise ShellConnectionError("Stale Enterprise identity. Reconnect first.")
        return self._identity

    def close(self) -> None:
        self.stale = True
        self._operations.clear()
        self._transport.close()

    def _json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            return self._transport.json(method, path, body=body, query=query)
        except ShellConnectionError as error:
            if (
                error.status is None
                or error.status in (401, 403)
                or error.status >= 500
            ):
                self.stale = True
            raise

    def _authenticate(self) -> EnterpriseIdentity:
        try:
            human = EnterpriseIdentity.model_validate(self._json("GET", "/v1/me"))
        except ValidationError:
            self.stale = True
            raise ShellConnectionError(
                "Invalid Enterprise identity response."
            ) from None
        if (
            human.tenant_id != self.profile.tenant
            or human.agent_id is not None
            or human.role == "service_agent"
            or (self._identity is not None and human != self._identity)
        ):
            self.stale = True
            raise ShellConnectionError(
                "Human identity or organization mismatch. Start a new session."
            )
        return human

    def reconnect(self) -> EnterpriseIdentity:
        self.stale = True
        self._operations.clear()
        human = self._authenticate()
        schema = self._json("GET", "/openapi.json")
        paths = schema.get("paths")
        if (
            not isinstance(paths, dict)
            or not isinstance(schema.get("info"), dict)
            or schema["info"].get("title") != "Syndra Enterprise"
        ):
            raise ShellConnectionError(
                "Unsupported server. Cannot discover Enterprise capabilities."
            )

        def advertised(path: str, method: str) -> bool:
            operations = paths.get(path)
            return isinstance(operations, dict) and isinstance(
                operations.get(method), dict
            )

        self._operations = {
            key for key, path in _READS.items() if advertised(path, "get")
        }
        if {"action", "agent"} <= self._operations and advertised(_APPROVAL, "post"):
            self._operations.add("decide")
        if (
            "lockdown" in self._operations
            and advertised(_READS["lockdown"], "put")
            and human.role in ("owner", "security_admin")
        ):
            self._operations.add("set_lockdown")
        self._identity = human
        self.stale = False
        return human

    def capabilities(self) -> tuple[str, ...]:
        """Server-advertised operations. The server authorizes each request."""
        return () if self.stale else tuple(sorted(self._operations))

    def _require(self, operation: str) -> None:
        if self.stale:
            raise ShellConnectionError("Stale Enterprise identity. Reconnect first.")
        if operation not in self._operations:
            raise ShellConnectionError(
                "Operation unavailable for this server or identity."
            )

    def read(
        self, operation: str, resource: str | None = None, *, offset: int = 0
    ) -> dict[str, Any]:
        self._require(operation)
        if operation not in _READS:
            raise ShellConnectionError("Unsupported Enterprise read.")
        template = _READS[operation]
        if ("{" in template) != (resource is not None):
            raise ShellConnectionError("Check the required Enterprise resource ID.")
        if not 0 <= offset <= 10000 or (offset and operation not in _PAGES):
            raise ShellConnectionError("Unsupported page offset.")
        path = template
        if resource is not None:
            path = re.sub(r"\{\w+\}", segment(resource), template)
        page = {"offset": offset, "limit": 50} if operation in _PAGES else None
        # Every read uses current server-side authorization. Pin the identity
        # as well, even if the same token's principal mapping has changed.
        self._authenticate()
        result = self._json("GET", path, query=page)
        if operation in {"action", "agent"} and result.get("id") != resource:
            self.stale = True
            raise ShellConnectionError("Unexpected resource identity. Reconnect first.")
        return result

    def decide(
        self, action: dict[str, Any], *, approve: bool, reason: str
    ) -> dict[str, Any]:
        with self._mutation_lock:
            self._require("decide")
            action_id = segment(action.get("id"))
            if (
                not reason.strip()
                or len(reason) > 500
                or not action.get("fingerprint")
                or "arguments" not in action
                or "approvals" not in action
                or action.get("initiator_id") == self.identity.id
                or action.get("state") != "PENDING_APPROVAL"
                or action.get("decision") != "REQUIRE_APPROVAL"
            ):
                raise ShellConnectionError(
                    "An independent pending action and reason are required."
                )
            agent = self.read("agent", segment(action.get("agent_id")))
            if (agent.get("project"), agent.get("environment")) != (
                self.profile.project,
                self.profile.environment,
            ):
                raise ShellConnectionError(
                    "Selected project or environment does not match this action."
                )
            if self.read("action", action_id) != action:
                raise ShellConnectionError(
                    "Action changed. Review the current request."
                )
            return self._json(
                "POST",
                _APPROVAL.format(action_id=action_id),
                body={"decision": "approve" if approve else "reject", "reason": reason},
            )

    def lockdown(
        self, current: dict[str, Any], *, enabled: bool, reason: str
    ) -> dict[str, Any]:
        with self._mutation_lock:
            self._require("set_lockdown")
            if (
                not reason.strip()
                or len(reason) > 500
                or current.get("enabled") is not (not enabled)
                or self.read("lockdown") != current
            ):
                raise ShellConnectionError(
                    "Refresh organization lockdown and provide a reason."
                )
            return self._json(
                "PUT", _READS["lockdown"], body={"enabled": enabled, "reason": reason}
            )
