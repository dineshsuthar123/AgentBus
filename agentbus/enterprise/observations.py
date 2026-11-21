"""Operator-registered reference observers for owned Git and HTTP resources."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Annotated, Literal

import httpx
from pydantic import Field, model_validator

from .audit import digest_json
from .db import TENANT_PATTERN
from .gateway.catalog import Connector
from .models import Identifier, Input, Outcome

OBSERVATION_OPERATIONS = {"git.ref.verify": "git", "http.document.verify": "http"}
GitOid = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]


class GitExpectation(Input):
    ref: Annotated[str, Field(
        min_length=12, max_length=200, pattern=r"^refs/(heads|tags)/[A-Za-z0-9._/-]+$",
    )]
    commit: GitOid


class HttpExpectation(Input):
    sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Target(Input):
    tenant: Annotated[str, Field(pattern=f"^{TENANT_PATTERN}$")]
    name: Identifier
    kind: Literal["git", "http"]
    location: Annotated[str, Field(min_length=1, max_length=2000)]
    revision: Identifier = "1"
    credential_env: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,127}$")] | None = None
    allow_private: bool = False
    development_http: bool = False

    @model_validator(mode="after")
    def check_destination(self):
        if self.kind == "git":
            path = Path(self.location)
            if not path.is_absolute() or not path.is_dir() or self.credential_env:
                raise ValueError("Git observers require an operator-managed absolute Git directory")
        else:
            Connector(
                tenant=self.tenant, name="observer", endpoint=self.location, revision="1",
                credential_env=self.credential_env, allow_private=self.allow_private,
                allow_development_http=self.development_http,
            )
        return self


def load_observers(path: str | None, *, preview: bool) -> dict[tuple[str, str, str], Target]:
    if not path:
        return {}
    with Path(path).open("rb") as handle:
        data = handle.read(256 * 1024 + 1)
    if len(data) > 256 * 1024:
        raise ValueError("Observer catalog exceeds 256 KiB")
    rows = json.loads(data)
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("Observer catalog requires up to 100 entries")
    targets = {}
    for record in rows:
        target = Target.model_validate(record)
        key = (target.tenant, target.kind, target.name)
        if key in targets or (target.development_http and not preview):
            raise ValueError("Duplicate or unavailable observation target")
        targets[key] = target
    return targets


def observe(target: Target, args: GitExpectation | HttpExpectation) -> tuple[Outcome, dict]:
    if isinstance(args, GitExpectation):
        return _observe_git(target, args)
    return _observe_http(target, args)


def _observe_git(target: Target, args: GitExpectation) -> tuple[Outcome, dict]:
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if name in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
    try:
        process = subprocess.run(
            ["git", "--git-dir", target.location, "rev-parse", "--verify", "--end-of-options", args.ref + "^{commit}"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "UNCERTAIN", {"source": "git.rev-parse", "reason": "observer unavailable"}
    source = process.stdout.strip().decode("ascii", errors="replace")
    if process.returncode or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", source):
        return "UNCERTAIN", {"source": "git.rev-parse", "reason": "current commit could not be resolved"}
    return ("VERIFIED_SUCCESS" if source == args.commit else "VERIFIED_FAILURE"), {
        "source": "git.rev-parse", "ref": args.ref, "observed_commit": source, "matched": source == args.commit,
    }


def _observe_http(target: Target, args: HttpExpectation) -> tuple[Outcome, dict]:
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if target.credential_env:
        secret = os.getenv(target.credential_env)
        if not secret:
            return "UNCERTAIN", {"source": "http.document.read", "reason": "observer credential unavailable"}
        headers["Authorization"] = "Bearer " + secret
    deadline = time.monotonic() + 8
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=4) as http:
            with http.stream("GET", target.location, headers=headers) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Unsupported encoding")
                body = bytearray()
                for block in response.iter_raw():
                    if time.monotonic() > deadline or len(body) + len(block) > 256 * 1024:
                        raise ValueError("Observer response too large")
                    body.extend(block)
                content_hash = digest_json(json.loads(body))
    except (httpx.HTTPError, UnicodeError, ValueError, RecursionError):
        return "UNCERTAIN", {"source": "http.document.read", "reason": "owned state could not be read"}
    return ("VERIFIED_SUCCESS" if content_hash == args.sha256 else "VERIFIED_FAILURE"), {
        "source": "http.document.read", "observed_state_digest": content_hash, "matched": content_hash == args.sha256,
    }
