"""Verified action adapter for a reviewed, local reftable Git repository."""
from __future__ import annotations

from hashlib import sha256
import json
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

import anyio
import httpx
from pydantic import ConfigDict, Field, model_validator

from .audit import digest_json
from .effects import (
    EffectProbe, GIT_REF_OPERATION, GIT_REF_RESOURCE, Observation, PinnedHttpConnector,
)
from .models import Input

GIT_NAME = r"[a-z0-9][a-z0-9_-]{0,63}"
Name = Annotated[str, Field(pattern=f"^{GIT_NAME}$")]
ObjectId = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
OperationId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
GIT_EVIDENCE_SOURCE = "git.reftable.operation_marker"


class GitRefAdvance(Input):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_old_oid: ObjectId
    new_oid: ObjectId

    @model_validator(mode="after")
    def nontrivial_advance(self):
        if self.expected_old_oid == self.new_oid or "0" * 64 in (self.expected_old_oid, self.new_oid):
            raise ValueError("An advance requires two distinct existing Git object IDs")
        return self


class GitTargetWrite(GitRefAdvance):
    repository_id: Name
    operation_id: OperationId


class GitOperationRecord(GitTargetWrite):
    branch: Name
    observed_oid: ObjectId
    result: Literal["applied", "conflict"]

    @model_validator(mode="after")
    def consistent_outcome(self):
        if self.result == "applied" and self.observed_oid != self.new_oid:
            raise ValueError("The applied record must observe the new commit")
        if self.result == "conflict" and self.observed_oid == self.expected_old_oid:
            raise ValueError("The conflict record must observe a different commit")
        return self


class GitReadEvidence(Input):
    model_config = ConfigDict(extra="forbid", strict=True)

    marker_oid: ObjectId
    observed_commit_oid: ObjectId
    record: GitOperationRecord


def marker_content(record: GitOperationRecord) -> bytes:
    return json.dumps(record.model_dump(), ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def marker_object_id(record: GitOperationRecord) -> str:
    content = marker_content(record)
    return sha256(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


class GitRefConnector(PinnedHttpConnector):
    kind: Literal["git_ref"]
    repository_id: Name
    branches: tuple[Name, ...] = Field(min_length=1, max_length=32)

    operation: ClassVar[str] = GIT_REF_OPERATION

    @model_validator(mode="after")
    def local_branch_profile(self):
        if urlsplit(self.origin).scheme != "http" or len(set(self.branches)) != len(self.branches):
            raise ValueError("Git requires a preview loopback target and unique reviewed branches")
        return self

    @property
    def profile_digest(self) -> str:
        return digest_json({"contract": self.operation, "version": 1, **self.model_dump()})

    def capability(self) -> dict:
        return {
            "id": self.name,
            "version": self.revision,
            "operation": self.operation,
            "contract_version": 1,
            "resource_template": f"git-ref:{self.name}:{{branch}}",
            "input_schema": GitRefAdvance.model_json_schema(),
            "precondition": "exact_oid_fast_forward",
            "verification": "independent_reftable_operation_marker",
            "recovery": "observation_only_after_dispatch_permit",
            "cancellation": "before_dispatch_permit",
        }

    def _branch(self, resource: str) -> str:
        target = GIT_REF_RESOURCE.fullmatch(resource)
        if target is None or target["connector"] != self.name or target["branch"] not in self.branches:
            raise ValueError("The resource must name a reviewed Git branch")
        return target["branch"]

    def validate(self, resource: str, arguments: dict) -> None:
        self._branch(resource)
        GitRefAdvance.model_validate(arguments)

    def _write(self, probe: EffectProbe) -> GitTargetWrite:
        return GitTargetWrite.model_validate({
            **probe.arguments, "repository_id": self.repository_id, "operation_id": probe.operation_id,
        })

    def dispatch(self, probe: EffectProbe) -> None:
        try:
            writer = self._credential(self.writer_credential_env)
            if writer == self._credential(self.observer_credential_env):
                raise ValueError("Git writer and observer credentials must differ")
            anyio.run(self._send, self._branch(probe.resource), self._write(probe), writer)
        except (ValueError, TimeoutError, httpx.HTTPError):
            return

    async def _send(self, branch: str, write: GitTargetWrite, credential: str) -> None:
        with anyio.fail_after(3):
            async with self._client(credential) as client:
                async with client.stream("PATCH", f"/v1/git/refs/{branch}", json=write.model_dump()):
                    pass

    def observe(self, probe: EffectProbe) -> Observation:
        try:
            return anyio.run(
                self._observe, self._branch(probe.resource), self._write(probe),
                self._credential(self.observer_credential_env),
            )
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            return Observation("UNCERTAIN", {"source": GIT_EVIDENCE_SOURCE, "reason": "operation_proof_unavailable"})

    async def _observe(self, branch: str, write: GitTargetWrite, credential: str) -> Observation:
        with anyio.fail_after(5):
            async with self._client(credential) as client:
                observed = GitReadEvidence.model_validate(
                    await self._read(client, f"/v1/git/operations/{write.operation_id}"),
                )
        record = observed.record
        if (record.branch != branch
                or record.model_dump(include=set(GitTargetWrite.model_fields)) != write.model_dump()
                or observed.marker_oid != marker_object_id(record)
                or observed.observed_commit_oid != record.observed_oid):
            return Observation("UNCERTAIN", {"source": GIT_EVIDENCE_SOURCE, "reason": "operation_proof_mismatch"})
        return Observation("VERIFIED_SUCCESS" if record.result == "applied" else "CONFLICT", {
            "source": GIT_EVIDENCE_SOURCE,
            "repository_id": record.repository_id,
            "branch": record.branch,
            "expected_old_oid": record.expected_old_oid,
            "new_oid": record.new_oid,
            "observed_oid": record.observed_oid,
            "marker_oid": observed.marker_oid,
            "postcondition_matches": record.result == "applied",
        })
