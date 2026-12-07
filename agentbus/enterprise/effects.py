"""Contracts and recovery storage for application-authoritative connector writes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
from typing import Annotated, ClassVar, Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import httpx
from pydantic import ConfigDict, Field, model_validator

from .audit import digest_json
from .db import TENANT_PATTERN
from .models import Identifier, Input, Outcome
from .telemetry import trace_context


INVOICE_OPERATION = "http.business.invoice.set_status"
GIT_REF_OPERATION = "git.ref.advance"
KUBERNETES_SCALE_OPERATION = "kubernetes.deployment.scale"
GITHUB_COMMIT_OPERATION = "github.branch.commit_text"
EFFECT_OPERATIONS = frozenset({INVOICE_OPERATION, GIT_REF_OPERATION, KUBERNETES_SCALE_OPERATION, GITHUB_COMMIT_OPERATION})
EFFECT_CHANNEL = "verified_effect"
_LEASE_SECONDS = 15
_DEADLINE_SECONDS = 120
_RESPONSE_LIMIT = 8192
_IDENTIFIER = r"[a-z0-9][a-z0-9_-]{0,63}"
_CREDENTIAL_ENV = r"^[A-Z][A-Z0-9_]{0,127}$"
KUBE_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
KUBERNETES_SCALE_RESOURCE = re.compile(rf"deployment:(?P<connector>{_IDENTIFIER}):(?P<deployment>{KUBE_LABEL})")
GITHUB_COMMIT_RESOURCE = re.compile(rf"github:(?P<connector>{_IDENTIFIER}):(?P<branch>{_IDENTIFIER})")
GIT_REF_RESOURCE = re.compile(rf"git-ref:(?P<connector>{_IDENTIFIER}):(?P<branch>{_IDENTIFIER})")
_RESOURCE = re.compile(rf"invoice:(?P<connector>{_IDENTIFIER}):(?P<invoice>{_IDENTIFIER})")
_EFFECT_RESOURCES = {
    INVOICE_OPERATION: _RESOURCE, GIT_REF_OPERATION: GIT_REF_RESOURCE,
    KUBERNETES_SCALE_OPERATION: KUBERNETES_SCALE_RESOURCE, GITHUB_COMMIT_OPERATION: GITHUB_COMMIT_RESOURCE,
}


class InvoiceStatus(Input):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=0, le=2**63 - 2)
    status: Literal["approved", "voided"]


class _OperationRecord(InvoiceStatus):
    operation_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    invoice: Annotated[str, Field(pattern=f"^{_IDENTIFIER}$")]
    result: Literal["applied", "conflict"]
    revision: int = Field(ge=0, le=2**63 - 1)


class _RevisionRecord(Input):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    invoice: Annotated[str, Field(pattern=f"^{_IDENTIFIER}$")]
    revision: int = Field(ge=1, le=2**63 - 1)
    status: Literal["draft", "approved", "voided"]


@dataclass(frozen=True)
class EffectProbe:
    tenant_id: str
    action_id: str
    connector_id: str
    connector_revision: str
    connector_digest: str
    approval_fingerprint: str
    operation_id: str
    workflow_job_id: str | None
    deadline_at: datetime
    verification_fence: int
    verification_dispatched_at: datetime | None
    operation: str
    resource: str
    arguments: dict
    traceparent: str | None


@dataclass(frozen=True)
class Observation:
    outcome: Outcome
    evidence: dict


@dataclass(frozen=True)
class PreDispatchConflict:
    """An independently observed precondition mismatch before any write was attempted."""

    evidence: dict


class VerifiedEffectConnector(Protocol):
    """A connector can authorize one write and independently prove its observed outcome."""

    tenant: str
    name: str
    revision: str
    operation: ClassVar[str]
    observe_at_deadline: ClassVar[bool]

    @property
    def profile_digest(self) -> str: ...

    def capability(self) -> dict: ...

    def validate(self, resource: str, arguments: dict) -> None: ...

    def dispatch(self, probe: EffectProbe) -> PreDispatchConflict | None: ...

    def observe(self, probe: EffectProbe) -> Observation: ...


class PinnedHttpConnector(Input):
    """Pinned origin and separate write/read credential configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    observe_at_deadline: ClassVar[bool] = False

    tenant: Annotated[str, Field(pattern=f"^{TENANT_PATTERN}$")]
    name: Annotated[str, Field(pattern=f"^{_IDENTIFIER}$")]
    revision: Identifier
    origin: Annotated[str, Field(min_length=1, max_length=128)]
    writer_credential_env: Annotated[str, Field(pattern=_CREDENTIAL_ENV)]
    observer_credential_env: Annotated[str, Field(pattern=_CREDENTIAL_ENV)]

    @model_validator(mode="after")
    def _validate_origin(self):
        origin = urlsplit(self.origin)
        try:
            address = ipaddress.ip_address(origin.hostname or "")
            port = origin.port
        except ValueError:
            raise ValueError("The connector origin must use a pinned IP address") from None
        if (origin.username is not None or origin.password is not None or origin.path not in ("", "/")
                or any(char in self.origin for char in ("%", "?", "#", "\\"))
                or any(not 33 <= ord(char) <= 126 for char in self.origin)
                or port == 0 or address.is_multicast
                or not (address.is_global and origin.scheme == "https"
                        or address.is_loopback and origin.scheme == "http")):
            raise ValueError("The connector requires an HTTPS IP origin or a preview loopback HTTP origin")
        if self.writer_credential_env == self.observer_credential_env:
            raise ValueError("Writer and observer must use separate credentials")
        return self

    @staticmethod
    def _credential(name: str) -> str:
        value = os.getenv(name)
        if value is None or re.fullmatch(r"[A-Za-z0-9._~+/-]{1,512}={0,8}", value) is None:
            raise ValueError("Connector credential is unavailable")
        return value

    def _client(self, credential: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.origin, trust_env=False, follow_redirects=False, timeout=3,
            headers={"Authorization": f"Bearer {credential}", "Accept": "application/json", "Accept-Encoding": "identity"},
        )

    @staticmethod
    async def _read(client: httpx.AsyncClient, path: str, *, limit: int = _RESPONSE_LIMIT) -> dict:
        async with client.stream("GET", path) as response:
            response.raise_for_status()
            if (response.headers.get("content-type", "").partition(";")[0].lower() != "application/json"
                    or response.headers.get("content-encoding", "identity").lower() != "identity"):
                raise ValueError("Unsupported evidence representation")
            data = bytearray()
            async for chunk in response.aiter_raw(limit):
                if len(data) + len(chunk) > limit:
                    raise ValueError("Evidence exceeds the connector response limit")
                data.extend(chunk)
            return json.loads(data, object_pairs_hook=_unique_fields)


class BusinessHttpConnector(PinnedHttpConnector):
    """Invoice transitions through a pinned origin and separate writer/reader credentials."""

    operation: ClassVar[str] = INVOICE_OPERATION

    @property
    def profile_digest(self) -> str:
        return digest_json({"contract": INVOICE_OPERATION, "version": 1, **self.model_dump()})

    def capability(self) -> dict:
        return {
            "id": self.name,
            "version": self.revision,
            "operation": INVOICE_OPERATION,
            "contract_version": 1,
            "resource_template": f"invoice:{self.name}:{{invoice}}",
            "input_schema": InvoiceStatus.model_json_schema(),
            "precondition": "revision_match",
            "verification": "independent_operation_and_revision_reads",
            "recovery": "observation_only_after_dispatch_permit",
            "cancellation": "before_dispatch_permit",
        }

    def _invoice(self, resource: str) -> str:
        target = _RESOURCE.fullmatch(resource)
        if target is None or target["connector"] != self.name:
            raise ValueError("The resource must identify an invoice at this connector")
        return target["invoice"]

    def validate(self, resource: str, arguments: dict) -> None:
        self._invoice(resource)
        InvoiceStatus.model_validate(arguments)

    def dispatch(self, probe: EffectProbe) -> None:
        """Send once. The acknowledgement status and response body confer no proof."""
        try:
            writer = self._credential(self.writer_credential_env)
            if writer == self._credential(self.observer_credential_env):
                raise ValueError("Writer and observer must use separate credentials")
            args = InvoiceStatus.model_validate(probe.arguments)
            invoice = self._invoice(probe.resource)
            anyio.run(self._send, invoice, args, probe.operation_id, writer)
        except (ValueError, TimeoutError, httpx.HTTPError):
            # A failed request might already have committed at the origin.
            return

    async def _send(self, invoice: str, args: InvoiceStatus, operation_id: str, writer: str) -> None:
        with anyio.fail_after(3):
            async with self._client(writer) as client:
                async with client.stream(
                    "PATCH", f"/v1/invoices/{invoice}/status",
                    headers={"Idempotency-Key": operation_id, "If-Match": f'"{args.expected_revision}"'},
                    json={"status": args.status},
                ):
                    pass

    def observe(self, probe: EffectProbe) -> Observation:
        try:
            observer = self._credential(self.observer_credential_env)
            args = InvoiceStatus.model_validate(probe.arguments)
            invoice = self._invoice(probe.resource)
            return anyio.run(self._observe, invoice, args, probe.operation_id, observer)
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            return unknown_observation("independent_observation_unavailable")

    async def _observe(
        self, invoice: str, args: InvoiceStatus, operation_id: str, observer: str,
    ) -> Observation:
        with anyio.fail_after(5):
            async with self._client(observer) as client:
                operation = _OperationRecord.model_validate(await self._read(client, f"/v1/operations/{operation_id}"))
                if (operation.operation_id, operation.invoice, operation.expected_revision, operation.status) != (
                    operation_id, invoice, args.expected_revision, args.status,
                ):
                    return unknown_observation("operation_identity_mismatch")
                evidence = {
                    "source": "business_http.operation_and_revision",
                    "operation_digest": digest_json(operation.model_dump(mode="json")),
                    "revision": operation.revision,
                }
                if operation.result == "conflict":
                    if operation.revision == args.expected_revision:
                        return unknown_observation("conflict_record_inconsistent")
                    return Observation("CONFLICT", evidence)

                record = _RevisionRecord.model_validate(
                    await self._read(client, f"/v1/invoices/{invoice}/revisions/{operation.revision}"),
                )
                if (record.operation_id, record.invoice, record.revision) != (operation_id, invoice, operation.revision):
                    return unknown_observation("revision_marker_mismatch")
                matched = record.revision == args.expected_revision + 1 and record.status == args.status
                return Observation("VERIFIED_SUCCESS" if matched else "PARTIAL_SUCCESS", {
                    **evidence, "revision_digest": digest_json(record.model_dump(mode="json")),
                    "observed_status": record.status, "postcondition_matches": matched,
                })

def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate evidence fields")
    return fields


def unknown_observation(reason: str) -> Observation:
    return Observation("UNCERTAIN", {"source": "business_http.operation_and_revision", "reason": reason})


EffectCatalog = dict[tuple[str, str], VerifiedEffectConnector]


def load_effect_connectors(path: str | None, *, preview: bool) -> EffectCatalog:
    if path is None:
        return {}
    with Path(path).open("rb") as stream:
        raw = stream.read(128 * 1024 + 1)
    if len(raw) > 128 * 1024:
        raise ValueError("Verified connector catalog exceeds 128 KiB")
    rows = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("Verified connector catalog requires up to 100 entries")

    from .git_effect import GitRefConnector
    from .github_effect import GitHubCommitConnector
    from .kubernetes_effect import KubernetesScaleConnector

    kinds = {"git_ref": GitRefConnector, "kubernetes_scale": KubernetesScaleConnector, "github_commit": GitHubCommitConnector}
    catalog: EffectCatalog = {}
    credentials: set[str] = set()
    kubernetes_targets: set[tuple[str, int, str, str]] = set()
    github_targets: set[tuple[str, int, str]] = set()
    for row in rows:
        try:
            kind = row.get("kind") if isinstance(row, dict) else None
            profile = kinds.get(kind, BusinessHttpConnector) if isinstance(kind, str) else BusinessHttpConnector
            connector = profile.model_validate(row)
        except ValueError:
            raise ValueError("Invalid verified connector configuration") from None
        key = (connector.tenant, connector.name)
        names = {connector.writer_credential_env, connector.observer_credential_env}
        if key in catalog or credentials & names or (urlsplit(connector.origin).scheme == "http" and not preview):
            raise ValueError("Duplicate connector, reused credential binding, or preview-only origin")
        if isinstance(connector, KubernetesScaleConnector):
            claimed = connector.target_keys
            if kubernetes_targets & claimed:
                raise ValueError("Duplicate Kubernetes Deployment target")
            kubernetes_targets.update(claimed)
        if isinstance(connector, GitHubCommitConnector):
            target = (connector.origin.rstrip("/"), connector.repository_id, connector.branch)
            if target in github_targets:
                raise ValueError("Duplicate GitHub branch target")
            github_targets.add(target)
        catalog[key] = connector
        credentials.update(names)
    return catalog


def resolve_connector(catalog: EffectCatalog, tenant: str, resource: str, operation: str) -> VerifiedEffectConnector | None:
    resource_pattern = _EFFECT_RESOURCES.get(operation)
    target = resource_pattern.fullmatch(resource) if resource_pattern is not None else None
    connector = catalog.get((tenant, target["connector"])) if target is not None else None
    return connector if connector is not None and connector.operation == operation else None


def record_intent(conn, row: dict, connector: VerifiedEffectConnector, workflow_job_id: str | None) -> EffectProbe:
    carrier: dict[str, str] = {}
    trace_context.inject(carrier)
    lease = conn.execute(
        """
        INSERT INTO action_reconciliation_outbox
            (tenant_id, action_id, channel, available_at, traceparent, verification_fence, verification_lease_until)
        VALUES (%s, %s, 'verified_effect', clock_timestamp(), %s, 1,
                clock_timestamp() + make_interval(secs => %s))
        RETURNING verification_fence, verification_dispatched_at, traceparent
        """,
        (row["tenant_id"], row["id"], carrier.get("traceparent"), _LEASE_SECONDS),
    ).fetchone()
    intent = conn.execute(
        """
        INSERT INTO verified_effect_intents
            (tenant_id, action_id, connector_id, connector_revision, connector_digest,
             approval_fingerprint, operation_id, workflow_job_id, deadline_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp() + make_interval(secs => %s))
        RETURNING *
        """,
        (row["tenant_id"], row["id"], connector.name, connector.revision,
         connector.profile_digest, row["fingerprint"], uuid4().hex, workflow_job_id, _DEADLINE_SECONDS),
    ).fetchone()
    return EffectProbe(**intent, **lease, operation=row["operation"], resource=row["resource"], arguments=row["arguments"])


def claim_probe(conn, tenant: str, action_id: str, *, immediate: bool = False) -> EffectProbe | None:
    lease = conn.execute(
        """
        UPDATE action_reconciliation_outbox SET verification_fence = verification_fence + 1,
            verification_lease_until = clock_timestamp() + make_interval(secs => %s)
        WHERE tenant_id = %s AND action_id = %s AND channel = 'verified_effect' AND processed_at IS NULL
          AND (verification_lease_until IS NULL OR verification_lease_until <= clock_timestamp())
          AND (%s OR available_at <= clock_timestamp())
        RETURNING verification_fence, verification_dispatched_at, traceparent
        """,
        (_LEASE_SECONDS, tenant, action_id, immediate),
    ).fetchone()
    if lease is None:
        return None
    record = conn.execute(
        """
        SELECT e.*, a.operation, a.resource, a.arguments
        FROM verified_effect_intents e JOIN actions a ON (a.tenant_id, a.id) = (e.tenant_id, e.action_id)
        WHERE e.tenant_id = %s AND e.action_id = %s AND a.fingerprint = e.approval_fingerprint
        """,
        (tenant, action_id),
    ).fetchone()
    if record is None:
        raise RuntimeError("Verified action outbox has no matching immutable intent")
    return EffectProbe(**record, **lease)


def start_dispatch(conn, probe: EffectProbe) -> datetime | None:
    row = conn.execute(
        """
        UPDATE action_reconciliation_outbox o SET verification_dispatched_at = clock_timestamp()
        FROM verified_effect_intents e
        WHERE (o.tenant_id, o.action_id) = (e.tenant_id, e.action_id)
          AND e.tenant_id = %s AND e.action_id = %s AND e.operation_id = %s AND e.approval_fingerprint = %s
          AND e.connector_digest = %s AND e.workflow_job_id IS NOT DISTINCT FROM %s
          AND e.deadline_at > clock_timestamp() AND o.verification_fence = 1
          AND o.verification_lease_until > clock_timestamp() AND o.verification_dispatched_at IS NULL
          AND o.processed_at IS NULL
        RETURNING o.verification_dispatched_at
        """,
        (probe.tenant_id, probe.action_id, probe.operation_id, probe.approval_fingerprint,
         probe.connector_digest, probe.workflow_job_id),
    ).fetchone()
    return row["verification_dispatched_at"] if row else None


def release_probe(conn, probe: EffectProbe, *, terminal: bool) -> bool:
    return bool(conn.execute(
        """
        UPDATE action_reconciliation_outbox SET verification_lease_until = NULL,
            available_at = CASE WHEN %s THEN available_at ELSE clock_timestamp() + make_interval(secs => %s) END
        WHERE tenant_id = %s AND action_id = %s AND verification_fence = %s
          AND verification_lease_until > clock_timestamp() AND processed_at IS NULL
        """,
        (terminal, min(2 ** min(probe.verification_fence, 4), 15),
         probe.tenant_id, probe.action_id, probe.verification_fence),
    ).rowcount)
