"""Exact GitHub branch commits with independent Git object verification."""
from __future__ import annotations

from base64 import b64decode, b64encode
from hashlib import sha256
import re
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

import anyio
import httpx
from pydantic import ConfigDict, Field, field_validator, model_validator

from .audit import digest_json
from .effects import (
    EffectProbe, GITHUB_COMMIT_OPERATION, GITHUB_COMMIT_RESOURCE, Observation, PinnedHttpConnector, PreDispatchConflict,
)
from .models import Input

_SHA = r"[0-9a-f]{40}"
Oid = Annotated[str, Field(pattern=f"^{_SHA}$")]
NodeId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_+/=-]{8,256}$")]
_HEADLINE = "Syndra reviewed text update"
_MUTATION = """mutation ApplyReviewedText($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}"""
_SOURCE = "github.branch_commit_tree_and_blob"
_BODY_LIMIT = 65536
_MAX_HISTORY = 8


class ReviewedTextCommit(Input):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_head_oid: Oid
    content: Annotated[str, Field(max_length=2048)]

    @field_validator("content")
    @classmethod
    def bounded_text(cls, content: str) -> str:
        if len(content.encode("utf-8")) > 2048 or any(ord(c) < 32 and c not in "\r\n\t" for c in content):
            raise ValueError("Provide at most 2 KiB of plain UTF-8 text")
        return content


class _ProviderObject(Input):
    model_config = ConfigDict(extra="ignore", strict=True)


class _Object(_ProviderObject):
    sha: Oid


class _BranchObject(_Object):
    type: Literal["commit"]


class _Reference(_ProviderObject):
    ref: str
    node_id: NodeId
    object: _BranchObject


class _Repository(_ProviderObject):
    id: int
    full_name: str


class _Commit(_Object):
    message: str
    parents: list[_Object] = Field(max_length=16)
    tree: _Object


class _Entry(_Object):
    path: Annotated[str, Field(min_length=1, max_length=4096)]
    mode: Literal["100644", "100755", "040000", "160000", "120000"]
    type: Literal["tree", "blob", "commit"]


class _Tree(_Object):
    truncated: Literal[False]
    tree: list[_Entry] = Field(max_length=256)

    def entries(self) -> dict[str, tuple]:
        mapped = {row.path: (row.type, row.mode, row.sha) for row in self.tree}
        if len(mapped) != len(self.tree) or any("/" in path for path in mapped):
            raise ValueError("Expected a complete nonrecursive Git root tree")
        return mapped


class _Blob(_Object):
    encoding: Literal["base64"]
    content: Annotated[str, Field(max_length=4096)]
    size: Annotated[int, Field(ge=0, le=2048)]

    def text_bytes(self) -> bytes:
        data = b64decode(self.content.replace("\r", "").replace("\n", ""), validate=True)
        if len(data) != self.size:
            raise ValueError("Wrong Git blob size")
        return data


def _marker(probe: EffectProbe) -> str:
    if (re.fullmatch(r"[0-9a-f]{32}", probe.operation_id) is None
            or re.fullmatch(r"[0-9a-f]{64}", probe.approval_fingerprint) is None):
        raise ValueError("Invalid verified operation marker")
    return f"Syndra-Operation: {probe.operation_id}\nSyndra-Approval: {probe.approval_fingerprint}"


def _unknown(reason: str) -> Observation:
    return Observation("UNCERTAIN", {"source": _SOURCE, "reason": reason})


class GitHubCommitConnector(PinnedHttpConnector):
    kind: Literal["github_commit"]
    owner: Annotated[str, Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$")]
    repository: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$")]
    repository_id: Annotated[int, Field(gt=0, le=2**63 - 1, strict=True)]
    branch: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
    branch_node_id: NodeId
    file: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}\.txt$")]

    operation: ClassVar[str] = GITHUB_COMMIT_OPERATION

    @model_validator(mode="after")
    def _validate_origin(self):
        if self.origin != "https://api.github.com":
            if urlsplit(self.origin).scheme != "http":
                raise ValueError("Use the hosted GitHub API or a loopback preview endpoint")
            super()._validate_origin()
        if self.writer_credential_env == self.observer_credential_env:
            raise ValueError("GitHub writer and observer credentials must differ")
        return self

    @property
    def profile_digest(self) -> str:
        return digest_json({"contract": self.operation, "version": 1, **self.model_dump()})

    def capability(self) -> dict:
        return {
            "id": self.name, "version": self.revision, "operation": self.operation,
            "contract_version": 1, "resource_template": f"github:{self.name}:{self.branch}",
            "input_schema": ReviewedTextCommit.model_json_schema(),
            "precondition": "exact_branch_node_and_expected_head_oid",
            "verification": "independent_commit_tree_and_blob_reads",
            "recovery": "observation_only_after_dispatch_permit",
            "cancellation": "before_dispatch_permit",
        }

    def validate(self, resource: str, arguments: dict) -> None:
        match = GITHUB_COMMIT_RESOURCE.fullmatch(resource)
        if match is None or (match["connector"], match["branch"]) != (self.name, self.branch):
            raise ValueError("The GitHub resource must identify the one reviewed branch")
        ReviewedTextCommit.model_validate(arguments)

    def _client(self, credential: str, *, rest: bool = True) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {credential}", "Accept": "application/json", "Accept-Encoding": "identity"}
        if rest:
            headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10",
                            "Cache-Control": "no-cache"})
        return httpx.AsyncClient(base_url=self.origin, trust_env=False, follow_redirects=False, timeout=3, headers=headers)

    @property
    def _base(self) -> str:
        return f"/repos/{self.owner}/{self.repository}"

    async def _read_object(self, client: httpx.AsyncClient, route: str) -> dict:
        return await self._read(client, self._base + route, limit=_BODY_LIMIT)

    async def _head(self, client: httpx.AsyncClient) -> str:
        repository = _Repository.model_validate(await self._read_object(client, ""))
        if (repository.id, repository.full_name.lower()) != (self.repository_id, f"{self.owner}/{self.repository}"):
            raise ValueError("GitHub repository identity changed")
        branch = _Reference.model_validate(await self._read_object(client, f"/git/ref/heads/{self.branch}"))
        if (branch.node_id, branch.ref) != (self.branch_node_id, f"refs/heads/{self.branch}"):
            raise ValueError("GitHub branch identity changed")
        return branch.object.sha

    def dispatch(self, probe: EffectProbe) -> PreDispatchConflict | None:
        try:
            writer = self._credential(self.writer_credential_env)
            observer = self._credential(self.observer_credential_env)
            if writer == observer:
                raise ValueError("GitHub writer and observer credentials must differ")
            return anyio.run(self._send, probe, writer, observer)
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            return None

    async def _send(self, probe: EffectProbe, writer: str, observer: str) -> PreDispatchConflict | None:
        self.validate(probe.resource, probe.arguments)
        request = ReviewedTextCommit.model_validate(probe.arguments)
        with anyio.fail_after(5):
            async with self._client(observer) as reader:
                head = await self._head(reader)
                if head != request.expected_head_oid:
                    return PreDispatchConflict({
                        "source": _SOURCE, "mutation_attempted": False, "branch": self.branch, "observed_head_oid": head,
                        "expected_head_oid": request.expected_head_oid, "repository_id": self.repository_id,
                    })
                base = await self._commit(reader, head)
                previous_file = (await self._tree(reader, base.tree.sha)).get(self.file)
            if previous_file is not None and previous_file[:2] != ("blob", "100644"):
                return PreDispatchConflict({
                    "source": _SOURCE, "mutation_attempted": False, "branch": self.branch, "observed_head_oid": head,
                    "repository_id": self.repository_id, "reason": "reviewed_path_is_not_a_regular_text_file",
                })
            variables = {"input": {
                "branch": {"id": self.branch_node_id}, "expectedHeadOid": request.expected_head_oid,
                "message": {"headline": _HEADLINE, "body": _marker(probe)},
                "fileChanges": {"additions": [{"path": self.file, "contents": b64encode(request.content.encode("utf-8")).decode("ascii")}]},
            }}
            async with self._client(writer, rest=False) as client:
                async with client.stream("POST", "/graphql", json={"query": _MUTATION, "variables": variables}):
                    pass
        return None

    def observe(self, probe: EffectProbe) -> Observation:
        try:
            return anyio.run(self._observe, probe, self._credential(self.observer_credential_env))
        except (ValueError, RecursionError, TimeoutError, httpx.HTTPError):
            return _unknown("independent_observation_unavailable")

    async def _commit(self, reader: httpx.AsyncClient, oid: str) -> _Commit:
        commit = _Commit.model_validate(await self._read_object(reader, f"/git/commits/{oid}"))
        if commit.sha != oid:
            raise ValueError("GitHub returned a different commit")
        return commit

    async def _tree(self, reader: httpx.AsyncClient, oid: str) -> dict:
        tree = _Tree.model_validate(await self._read_object(reader, f"/git/trees/{oid}"))
        if tree.sha != oid:
            raise ValueError("GitHub returned a different tree")
        return tree.entries()

    async def _observe(self, probe: EffectProbe, observer: str) -> Observation:
        self.validate(probe.resource, probe.arguments)
        request = ReviewedTextCommit.model_validate(probe.arguments)
        message = _HEADLINE + "\n\n" + _marker(probe)
        with anyio.fail_after(5):
            async with self._client(observer) as reader:
                head = oid = await self._head(reader)
                for _ in range(_MAX_HISTORY):
                    if oid == request.expected_head_oid:
                        break
                    candidate = await self._commit(reader, oid)
                    if candidate.message.rstrip("\n") == message:
                        if [parent.sha for parent in candidate.parents] != [request.expected_head_oid]:
                            return _unknown("commit_parent_mismatch")
                        return await self._verify_file(reader, candidate, request, head)
                    if not candidate.parents:
                        break
                    oid = candidate.parents[0].sha
        return _unknown("operation_commit_not_in_bounded_branch_history")

    async def _verify_file(self, reader: httpx.AsyncClient, commit: _Commit, request: ReviewedTextCommit, head: str) -> Observation:
        prior = await self._commit(reader, request.expected_head_oid)
        old_tree, new_tree = await self._tree(reader, prior.tree.sha), await self._tree(reader, commit.tree.sha)
        old_tree.pop(self.file, None)
        updated = new_tree.pop(self.file, None)
        matched = old_tree == new_tree and updated is not None and updated[:2] == ("blob", "100644")
        intended = request.content.encode("utf-8")
        if matched:
            blob = _Blob.model_validate(await self._read_object(reader, f"/git/blobs/{updated[2]}"))
            matched = blob.sha == updated[2] and blob.text_bytes() == intended
        return Observation("VERIFIED_SUCCESS" if matched else "PARTIAL_SUCCESS", {
            "source": _SOURCE, "repository_id": self.repository_id, "branch": self.branch,
            "approved_parent_oid": request.expected_head_oid, "commit_oid": commit.sha, "observed_head_oid": head,
            "old_tree_oid": prior.tree.sha, "new_tree_oid": commit.tree.sha, "file": self.file,
            "approved_content_sha256": sha256(intended).hexdigest(), "postcondition_matches": matched,
        })
