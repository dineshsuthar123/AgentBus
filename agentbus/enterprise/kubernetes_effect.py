"""Conditional Deployment scale with independently observed Kubernetes evidence."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

import anyio
import httpx
from pydantic import ConfigDict, Field, PrivateAttr, model_validator

from .audit import digest_json
from .effects import (
    EffectProbe, KUBE_LABEL, KUBERNETES_SCALE_OPERATION, KUBERNETES_SCALE_RESOURCE, Observation,
    PinnedHttpConnector, PreDispatchConflict, _unique_fields,
)
from .models import Input

Name = Annotated[str, Field(pattern=f"^{KUBE_LABEL}$")]
Uid = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
ResourceVersion = Annotated[str, Field(pattern=r"^[\x21-\x7e]{1,128}$")]
Replicas = Annotated[int, Field(ge=0, le=2**31 - 1)]
Generation = Annotated[int, Field(ge=1, le=2**63 - 2)]
_MAX_MARKERS = 64
_MARKER_PREFIX = "syndra.io/scale-"
_SOURCE = "kubernetes.deployment.annotation_and_status"


class DeploymentScale(Input):
    model_config = ConfigDict(extra="forbid", strict=True)

    uid: Uid
    resource_version: ResourceVersion
    expected_replicas: Replicas
    replicas: Annotated[int, Field(ge=0, le=32)]

    @model_validator(mode="after")
    def real_change(self):
        if self.expected_replicas == self.replicas:
            raise ValueError("Deployment scale requires a different replica count")
        return self


class _ScaleRecord(DeploymentScale):
    version: Literal[1]
    operation_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    namespace: Name
    deployment: Name
    previous_generation: Generation


class _KubernetesObject(Input):
    model_config = ConfigDict(extra="ignore", strict=True)


class _Metadata(_KubernetesObject):
    name: Name
    namespace: Name
    uid: Uid
    resourceVersion: ResourceVersion
    generation: Generation
    annotations: dict[str, str] | None = None
    deletionTimestamp: str | None = None


class _Spec(_KubernetesObject):
    replicas: Replicas


class _Condition(_KubernetesObject):
    type: str
    status: str
    reason: str | None = None


class _Status(_KubernetesObject):
    observedGeneration: Generation | None = None
    replicas: Replicas = 0
    updatedReplicas: Replicas = 0
    readyReplicas: Replicas = 0
    availableReplicas: Replicas = 0
    unavailableReplicas: Replicas = 0
    conditions: list[_Condition] = Field(default_factory=list, max_length=32)

    def ready(self, expected: int) -> bool:
        return (self.replicas == self.updatedReplicas == self.readyReplicas == self.availableReplicas == expected
                and self.unavailableReplicas == 0)

    def progress_deadline_exceeded(self) -> bool:
        return any(
            (item.type, item.status, item.reason) == ("Progressing", "False", "ProgressDeadlineExceeded")
            for item in self.conditions
        )


class _Deployment(_KubernetesObject):
    apiVersion: Literal["apps/v1"]
    kind: Literal["Deployment"]
    metadata: _Metadata
    spec: _Spec
    status: _Status = Field(default_factory=_Status)


def _document(record: _ScaleRecord) -> str:
    return json.dumps(record.model_dump(), ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _preconditions(snapshot: _Deployment) -> list[dict]:
    return [
        {"op": "test", "path": "/metadata/uid", "value": snapshot.metadata.uid},
        {"op": "test", "path": "/metadata/resourceVersion", "value": snapshot.metadata.resourceVersion},
        {"op": "test", "path": "/metadata/generation", "value": snapshot.metadata.generation},
        {"op": "test", "path": "/spec/replicas", "value": snapshot.spec.replicas},
    ]


def _patch(snapshot: _Deployment, request: DeploymentScale, operation_id: str) -> list[dict] | None:
    metadata = snapshot.metadata
    annotations = metadata.annotations or {}
    key = _MARKER_PREFIX + operation_id
    if (metadata.uid != request.uid or metadata.deletionTimestamp is not None or key in annotations
            or sum(name.startswith(_MARKER_PREFIX) for name in annotations) >= _MAX_MARKERS):
        return None
    record = _ScaleRecord(
        **request.model_dump(), version=1, operation_id=operation_id, namespace=metadata.namespace,
        deployment=metadata.name, previous_generation=metadata.generation,
    )
    result = _preconditions(snapshot)
    result.append({"op": "replace", "path": "/spec/replicas", "value": request.replicas})
    if metadata.annotations is None:
        result.append({"op": "add", "path": "/metadata/annotations", "value": {key: _document(record)}})
    else:
        # The key derives from a fixed prefix and a hexadecimal operation ID.
        result.append({"op": "add", "path": "/metadata/annotations/" + key.replace("/", "~1"), "value": _document(record)})
    return result


class KubernetesScaleConnector(PinnedHttpConnector):
    kind: Literal["kubernetes_scale"]
    namespace: Name
    deployments: tuple[Name, ...] = Field(min_length=1, max_length=32)
    ca_file: Annotated[str, Field(min_length=1, max_length=1024)] | None = None
    ca_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None

    operation: ClassVar[str] = KUBERNETES_SCALE_OPERATION
    observe_at_deadline: ClassVar[bool] = True
    _tls_context: ssl.SSLContext | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _validate_origin(self):
        origin = urlsplit(self.origin)
        try:
            address = ipaddress.ip_address(origin.hostname or "")
            port = origin.port
        except ValueError:
            raise ValueError("Kubernetes requires a reviewed numeric API address") from None
        if (origin.username is not None or origin.password is not None or origin.path not in ("", "/")
                or any(char in self.origin for char in ("%", "?", "#", "\\"))
                or any(not 33 <= ord(char) <= 126 for char in self.origin)
                or port == 0 or address.is_multicast or address.is_link_local or address.is_unspecified
                or not (origin.scheme == "https" and (address.is_private or address.is_global)
                        or origin.scheme == "http" and address.is_loopback)):
            raise ValueError("Kubernetes requires a pinned HTTPS API or a preview loopback API")
        if (self.writer_credential_env == self.observer_credential_env
                or len(set(self.deployments)) != len(self.deployments)):
            raise ValueError("Configure distinct Kubernetes identities and exact Deployment names")
        if origin.scheme == "https":
            if not self.ca_file or not self.ca_sha256 or not Path(self.ca_file).is_absolute():
                raise ValueError("Configure the absolute path and SHA-256 of the Kubernetes API CA")
            try:
                with Path(self.ca_file).open("rb") as stream:
                    ca = stream.read(65537)
                if len(ca) > 65536 or sha256(ca).hexdigest() != self.ca_sha256:
                    raise ValueError("Kubernetes CA does not match the reviewed fingerprint")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_verify_locations(cadata=ca.decode("ascii"))
            except (OSError, UnicodeError):
                raise ValueError("Kubernetes CA file could not be loaded") from None
            self._tls_context = context
        elif self.ca_file is not None or self.ca_sha256 is not None:
            raise ValueError("Loopback preview does not use a CA file")
        return self

    @property
    def profile_digest(self) -> str:
        return digest_json({"contract": self.operation, "version": 1, **self.model_dump()})

    @property
    def target_keys(self) -> set[tuple[str, int, str, str]]:
        endpoint = urlsplit(self.origin)
        address = str(ipaddress.ip_address(endpoint.hostname))
        port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
        return {(address, port, self.namespace, name) for name in self.deployments}

    def capability(self) -> dict:
        return {
            "id": self.name,
            "version": self.revision,
            "operation": self.operation,
            "contract_version": 1,
            "resource_template": f"deployment:{self.name}:{{deployment}}",
            "input_schema": DeploymentScale.model_json_schema(),
            "precondition": "exact_uid_resource_version_and_replicas",
            "verification": "independent_deployment_annotation_and_replica_status",
            "recovery": "observation_only_after_dispatch_permit",
            "cancellation": "before_dispatch_permit",
        }

    def _name(self, resource: str) -> str:
        match = KUBERNETES_SCALE_RESOURCE.fullmatch(resource)
        if match is None or match["connector"] != self.name or match["deployment"] not in self.deployments:
            raise ValueError("The scale must name a reviewed Deployment")
        return match["deployment"]

    def validate(self, resource: str, arguments: dict) -> None:
        self._name(resource)
        DeploymentScale.model_validate(arguments)

    @staticmethod
    def _credential(name: str) -> str:
        token = os.getenv(name)
        if token is None or re.fullmatch(r"[A-Za-z0-9._~+/-]{16,8192}={0,8}", token) is None:
            raise ValueError("The Kubernetes credential is unavailable")
        return token

    def _client(self, credential: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.origin, trust_env=False, follow_redirects=False, timeout=3,
            verify=self._tls_context if self._tls_context is not None else True,
            headers={"Authorization": f"Bearer {credential}", "Accept": "application/json", "Accept-Encoding": "identity"},
        )

    def _route(self, name: str) -> str:
        return f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{name}"

    async def _snapshot(self, name: str, observer: str) -> _Deployment:
        async with self._client(observer) as client:
            snapshot = _Deployment.model_validate(await self._read(client, self._route(name), limit=65536))
        if (snapshot.metadata.namespace, snapshot.metadata.name) != (self.namespace, name):
            raise ValueError("Kubernetes returned a different Deployment")
        return snapshot

    def dispatch(self, probe: EffectProbe) -> PreDispatchConflict | None:
        try:
            writer = self._credential(self.writer_credential_env)
            observer = self._credential(self.observer_credential_env)
            if writer == observer:
                raise ValueError("Kubernetes writer and observer credentials must differ")
            return anyio.run(self._send, probe, writer, observer)
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            return None

    async def _send(self, probe: EffectProbe, writer: str, observer: str) -> PreDispatchConflict | None:
        name, request = self._name(probe.resource), DeploymentScale.model_validate(probe.arguments)
        with anyio.fail_after(5):
            snapshot = await self._snapshot(name, observer)
            if _MARKER_PREFIX + probe.operation_id in (snapshot.metadata.annotations or {}):
                return None
            observed = (snapshot.metadata.uid, snapshot.metadata.resourceVersion, snapshot.spec.replicas)
            if observed != (request.uid, request.resource_version, request.expected_replicas):
                return PreDispatchConflict({
                    "source": _SOURCE, "phase": "PRECONDITION_CONFLICT", "patch_attempted": False,
                    "namespace": self.namespace, "deployment": name, "expected_uid": request.uid,
                    "observed_uid": observed[0], "precondition_resource_version": request.resource_version,
                    "observed_resource_version": observed[1], "observed_replicas": observed[2],
                })
            changes = _patch(snapshot, request, probe.operation_id)
            if changes is None:
                return None
            async with self._client(writer) as client:
                async with client.stream(
                    "PATCH", self._route(name), headers={"Content-Type": "application/json-patch+json"}, json=changes,
                ):
                    pass
        return None

    def observe(self, probe: EffectProbe) -> Observation:
        try:
            return anyio.run(self._observe, probe, self._credential(self.observer_credential_env))
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            return _uncertain("independent_observation_unavailable")

    async def _observe(self, probe: EffectProbe, observer: str) -> Observation:
        name = self._name(probe.resource)
        request = DeploymentScale.model_validate(probe.arguments)
        with anyio.fail_after(5):
            snapshot = await self._snapshot(name, observer)
        if snapshot.metadata.uid != request.uid:
            return _uncertain("deployment_identity_changed")
        document = (snapshot.metadata.annotations or {}).get(_MARKER_PREFIX + probe.operation_id)
        if document is None:
            return _uncertain("operation_marker_missing")
        if len(document) > 2048:
            return _uncertain("operation_marker_invalid")
        record = _ScaleRecord.model_validate(json.loads(document, object_pairs_hook=_unique_fields))
        if (document != _document(record) or (record.operation_id, record.namespace, record.deployment)
                != (probe.operation_id, self.namespace, name)
                or record.model_dump(include=set(DeploymentScale.model_fields)) != request.model_dump()):
            return _uncertain("operation_marker_mismatch")
        proof = {
            "source": _SOURCE, "namespace": self.namespace, "deployment": name, "uid": request.uid,
            "precondition_resource_version": request.resource_version, "desired_replicas": request.replicas,
            "annotation_digest": digest_json(record.model_dump()),
        }
        return _observe_rollout(snapshot, record, probe.deadline_at, proof)


def _uncertain(reason: str) -> Observation:
    return Observation("UNCERTAIN", {"source": _SOURCE, "phase": "UNRESOLVED", "reason": reason})


def _observe_rollout(snapshot: _Deployment, record: _ScaleRecord, deadline: datetime, proof: dict) -> Observation:
    generation = record.previous_generation + 1
    current = snapshot.metadata.generation
    status = snapshot.status
    if current < generation or (status.observedGeneration is not None and status.observedGeneration > current):
        return _uncertain("deployment_generation_inconsistent")
    proof = {**proof, "patch_observed": True, "applied_generation": generation, "current_generation": current,
             "controller_observed_generation": status.observedGeneration, "ready_replicas": status.readyReplicas,
             "available_replicas": status.availableReplicas}
    if current != generation or snapshot.spec.replicas != record.replicas or snapshot.metadata.deletionTimestamp is not None:
        return Observation("PARTIAL_SUCCESS", {**proof, "phase": "SUPERSEDED", "postcondition_matches": False})
    if status.observedGeneration == generation:
        if status.ready(record.replicas):
            return Observation("VERIFIED_SUCCESS", {**proof, "phase": "READY", "postcondition_matches": True})
        if status.progress_deadline_exceeded():
            return Observation("PARTIAL_SUCCESS", {**proof, "phase": "ROLLOUT_FAILED", "postcondition_matches": False})
    if datetime.now(timezone.utc) >= deadline:
        return Observation("PARTIAL_SUCCESS", {**proof, "phase": "READINESS_DEADLINE", "postcondition_matches": False})
    return Observation("UNCERTAIN", {**proof, "phase": "ROLLOUT_IN_PROGRESS"})
