"""Loopback-only Git target for the verified ref-advance preview profile."""
from __future__ import annotations

import argparse
from hmac import compare_digest
import json
import os
from pathlib import Path
import re
from shutil import which
import subprocess

import anyio
from fastapi import FastAPI, HTTPException, Request, Response
from starlette.requests import ClientDisconnect

from .effects import PinnedHttpConnector, _unique_fields
from .git_effect import (
    GIT_NAME, GitOperationRecord, GitReadEvidence, GitTargetWrite, marker_content, marker_object_id,
)

_OPERATION_ID = r"[0-9a-f]{32}"
_OBJECT_ID = r"[0-9a-f]{64}"
_LIMIT = 4096


class GitRefTarget:
    def __init__(self, *, repository: Path, repository_id: str, branches: tuple[str, ...], git: Path):
        if not repository.is_absolute() or repository.resolve(strict=True) != repository or not repository.is_dir():
            raise ValueError("Configure an exact, absolute bare repository path")
        if not git.is_absolute() or not git.is_file():
            raise ValueError("Configure an absolute path to the trusted Git executable")
        if (not re.fullmatch(GIT_NAME, repository_id) or not 1 <= len(branches) <= 32
                or len(set(branches)) != len(branches) or not all(re.fullmatch(GIT_NAME, name) for name in branches)):
            raise ValueError("Configure a repository identity and unique reviewed branch names")
        self.repository = repository
        self.repository_id = repository_id
        self.branches = frozenset(branches)
        self.git = git
        # Git for Windows can require these to resolve its own process dependencies.
        self._env = {key: value for key, value in os.environ.items() if key.lower() in
                     {"systemroot", "windir", "path", "comspec", "temp", "tmp"}}
        self._env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
                         GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
        if self._run("rev-parse", "--is-bare-repository", "--show-object-format", "--show-ref-format") != (
            b"true\nsha256\nreftable"
        ):
            raise ValueError("The Git target requires a bare SHA-256 repository with the reftable backend")

    def _run(self, *args: str, stdin: bytes | None = None) -> bytes | None:
        try:
            result = subprocess.run(
                (str(self.git), "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsync=committed",
                 "--git-dir", str(self.repository), *args),
                input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=self.repository.parent,
                env=self._env, timeout=1.5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout.strip().replace(b"\r\n", b"\n") if result.returncode == 0 else None

    @staticmethod
    def _head(branch: str) -> str:
        return f"refs/heads/{branch}"

    @staticmethod
    def _marker(operation_id: str, entry: str) -> str:
        return f"refs/syndra/effects/{operation_id}/{entry}"

    def _oid(self, ref: str) -> str | None:
        value = self._run("show-ref", "--verify", "--hash", ref)
        return value.decode("ascii") if value and re.fullmatch(_OBJECT_ID.encode(), value) else None

    def mutate(self, branch: str, write: GitTargetWrite) -> bool:
        if branch not in self.branches or write.repository_id != self.repository_id:
            return False
        head = self._head(branch)
        observed_oid = self._oid(head)
        if observed_oid is None or self._run("cat-file", "-t", observed_oid) != b"commit":
            return False
        if observed_oid == write.expected_old_oid:
            if (self._run("cat-file", "-t", write.new_oid) != b"commit"
                    or self._run("merge-base", "--is-ancestor", write.expected_old_oid, write.new_oid) is None):
                return False
            update = f"update {head} {write.new_oid} {write.expected_old_oid}"
            observed_oid, result = write.new_oid, "applied"
        else:
            update, result = f"verify {head} {observed_oid}", "conflict"
        record = GitOperationRecord(**write.model_dump(), branch=branch, observed_oid=observed_oid, result=result)
        marker = marker_object_id(record)
        if self._run("hash-object", "-t", "blob", "-w", "--stdin", stdin=marker_content(record)) != marker.encode("ascii"):
            return False
        # Pin both the marker and observed commit in the same reftable commit as the branch CAS.
        record_ref = self._marker(write.operation_id, "record")
        commit_ref = self._marker(write.operation_id, "commit")
        commands = "\n".join((
            "start", "option no-deref", update,
            "option no-deref", f"create {record_ref} {marker}",
            "option no-deref", f"create {commit_ref} {observed_oid}", "prepare", "commit", "",
        ))
        return self._run("update-ref", "--stdin", stdin=commands.encode("ascii")) is not None

    def observe(self, operation_id: str) -> GitReadEvidence | None:
        if not re.fullmatch(_OPERATION_ID, operation_id):
            return None
        marker_oid = self._oid(self._marker(operation_id, "record"))
        if marker_oid is None:
            return None
        size = self._run("cat-file", "-s", marker_oid)
        if size is None or not size.isdigit() or len(size) > 4 or int(size) > _LIMIT:
            return None
        content = self._run("cat-file", "blob", marker_oid)
        if content is None or len(content) != int(size):
            return None
        try:
            record = GitOperationRecord.model_validate(json.loads(content, object_pairs_hook=_unique_fields))
        except (ValueError, RecursionError):
            return None
        if (content != marker_content(record) or marker_oid != marker_object_id(record)
                or record.operation_id != operation_id or record.repository_id != self.repository_id
                or record.branch not in self.branches or self._oid(self._marker(operation_id, "commit")) != record.observed_oid
                or self._run("cat-file", "-t", record.observed_oid) != b"commit"):
            return None
        return GitReadEvidence(marker_oid=marker_oid, observed_commit_oid=record.observed_oid, record=record)


def create_app(target: GitRefTarget, writer: str, observer: str) -> FastAPI:
    if writer == observer or any(re.fullmatch(r"[A-Za-z0-9._~+/-]{24,512}={0,8}", key) is None
                                 for key in (writer, observer)):
        raise ValueError("Configure distinct Git writer and observer credentials")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    writer_slots = anyio.Semaphore(2)
    observer_slots = anyio.Semaphore(4)

    async def target_call(slots, operation, *args):
        try:
            slots.acquire_nowait()
        except anyio.WouldBlock:
            raise HTTPException(429, "Git target is busy", headers={"Retry-After": "1"}) from None
        try:
            return await anyio.to_thread.run_sync(operation, *args)
        finally:
            slots.release()

    def authorized(request: Request, key: str) -> None:
        headers = request.headers.getlist("authorization")
        if len(headers) != 1 or not headers[0].isascii() or not compare_digest(headers[0], "Bearer " + key):
            raise HTTPException(401, "Git target credential required", headers={"WWW-Authenticate": "Bearer"})

    @app.patch("/v1/git/refs/{branch}")
    async def mutate(branch: str, request: Request):
        authorized(request, writer)
        if branch not in target.branches:
            raise HTTPException(404, "Git ref unavailable")
        try:
            with anyio.fail_after(2):
                data = bytearray()
                async for part in request.stream():
                    if len(data) + len(part) > _LIMIT:
                        raise HTTPException(413, "Git update exceeds the request limit")
                    data.extend(part)
            write = GitTargetWrite.model_validate(json.loads(data, object_pairs_hook=_unique_fields))
        except (ValueError, RecursionError, TimeoutError, ClientDisconnect):
            raise HTTPException(422, "Invalid Git update") from None
        committed = await target_call(writer_slots, target.mutate, branch, write)
        return Response(status_code=204 if committed else 409, headers={"Cache-Control": "no-store"})

    @app.get("/v1/git/operations/{operation_id}", response_model=GitReadEvidence)
    async def observe(operation_id: str, request: Request, response: Response):
        authorized(request, observer)
        record = await target_call(observer_slots, target.observe, operation_id)
        if record is None:
            raise HTTPException(404, "Git operation evidence unavailable")
        response.headers["Cache-Control"] = "no-store"
        return record

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--branch", action="append", required=True)
    parser.add_argument("--git", type=Path, default=which("git"))
    parser.add_argument("--port", type=int, default=19865)
    args = parser.parse_args()
    if not args.git or not 1024 <= args.port <= 65535:
        parser.error("Use an absolute Git executable and a loopback port from 1024 to 65535.")
    target = GitRefTarget(repository=args.repository, repository_id=args.repository_id,
                          branches=tuple(args.branch), git=args.git)
    app = create_app(target, PinnedHttpConnector._credential("SYNDRA_GIT_TARGET_WRITER"),
                     PinnedHttpConnector._credential("SYNDRA_GIT_TARGET_OBSERVER"))
    uvicorn.run(app, host="127.0.0.1", port=args.port, limit_concurrency=16, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
