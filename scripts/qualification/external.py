"""Strict inert wire format for maintainer qualification, version 1."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import TypedDict

from agentbus.security.redaction import redact_diagnostic_text

from .evidence import require

# These are minimums fixed by the reviewed candidate. A packet cannot edit
# scope, select fewer platforms or claim an exemption for an omitted case.
CELLS = {
    "matrix": [
        f"{os_name}-cp3{minor}-utf8-{mode}"
        for os_name in ("windows", "linux")
        for minor in range(11, 15)
        for mode in (0, 1)
    ],
    "terminal": ["windows-terminal", "linux-terminal"],
    "live-quality": [
        f"{host}-utf8-{mode}" for host in ("windows", "hosted") for mode in (0, 1)
    ],
    "production": ["linux-three-domains"],
    "capacity": ["linux-production-load"],
    "fleet": ["linux-multi-cell"],
    "assurance": ["independent-assessment"],
}
CASES = {
    "matrix": "isolated-install cli daemon shell studio vscode upgrade rollback quarantine",
    "terminal": (
        "keyboard-only screen-reader glyphs paste focus-restoration detach "
        "fresh-terminal-recovery command-entry echo idle burst paging snapshot "
        "authenticated-stream stalled-read-cancel"
    ),
    "live-quality": (
        "itsdangerous-padding javascript bug-fix refactor legitimate-rejection "
        "mutation-kills upstream-suite live-review cost-ledger trace-integrity replay"
    ),
    "production": (
        "independent-domains partition primary-pause quorum-loss fencing "
        "stale-primary tls identity writer-observer key-rotation pitr quarantine "
        "external-authority receipts immutable-readback failover-rto restore-rpo"
    ),
    "capacity": (
        "open-repeat-1 open-repeat-2 healthy slow-stream closed degraded "
        "commit-loss stale-worker timely-tail control-denials end-backlog "
        "checkpoints cost overload isolation retention soak-24h"
    ),
    "fleet": (
        "provision offboard transfer-single-authority ingress noisy-tenants "
        "cell-failover fleet-recovery entitlements billing custody"
    ),
    "assurance": (
        "threat-model findings-retest supply-chain independent-security "
        "warning-dispositions release-authority"
    ),
}


def contract(profile, gate, state, capabilities):
    """Return the exact scope an external producer must exercise and sign."""
    inputs = state["inputs"]
    cases = CASES[gate].split()
    if gate == "assurance":
        cases += sorted(
            case
            for row in capabilities
            if profile in row["profiles"]
            for case in row["requirements"]
        )
    return {
        "profile": profile,
        "gate": gate,
        "campaign_sha256": state["identity"],
        "candidate": inputs["source"]["sha"],
        "source_tree": inputs["source"]["tree"],
        "artifacts": inputs["artifacts"],
        "configuration_sha256": inputs["config_sha256"],
        "procedure": f"{gate}-v1",
        "workload": f"{profile}-{gate}-v1",
        "expected": {cell: cases for cell in CELLS[gate]},
        # Bind the last release review to the executable gate history. A
        # subsequent automated rerun requires a fresh release decision.
        "automated_sha256": digest(canonical(state)) if gate == "assurance" else None,
    }


def canonical(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("ascii")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
GitID = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
Signature = Annotated[str, Field(pattern=r"^[a-f0-9]{128}$")]
Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,95}$")]
Timestamp = Annotated[str, Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")]
Scope = Annotated[str, Field(pattern=r"^[a-z-]+/[a-z-]+$")]


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class GitHubRun(Wire):
    repository: Literal["dineshsuthar123/AgentBus"]
    repository_id: Literal[1295666253]
    app_id: Literal[15368]
    workflow: Literal[
        ".github/workflows/ci.yml", ".github/workflows/enterprise-preview.yml"
    ]
    branch: Literal["main"]
    event: Literal["push"]
    commit: GitID
    run_id: int = Field(gt=0)
    attempt: int = Field(gt=0)


class CampaignContract(TypedDict):
    profile: Literal["native", "self-hosted", "saas"]
    gate: Name
    campaign_sha256: Digest
    candidate: GitID
    source_tree: GitID
    artifacts: dict[str, Digest]
    configuration_sha256: Digest
    procedure: Name
    workload: Name
    expected: dict[Name, list[Name]]
    automated_sha256: Digest | None


class Evidence(Wire):
    version: Literal["syndra-evidence-v1"]
    # Also checked by canonical byte comparison with the current checkout.
    contract: CampaignContract
    producer: Name
    started: Timestamp
    finished: Timestamp
    ci: GitHubRun | None
    attachments: dict[Name, Digest]
    supersedes: Digest | None
    signature: Signature


class Review(Wire):
    version: Literal["syndra-review-v1"]
    scope: Scope
    evidence_sha256: Digest
    reviewer: Name
    decision: Literal["ACCEPT", "REJECT", "REVOKE"]
    decided: Timestamp
    expires: Timestamp
    rationale_sha256: Digest
    supersedes: Digest | None
    signature: Signature


class Outcome(Wire):
    status: Literal["PASS", "FAIL", "BLOCKED", "NOT_RUN"]
    record_sha256: Digest | None
    executions: int = Field(ge=0, le=10_000_000)


class Observation(Wire):
    version: Literal["syndra-observation-v1"]
    cell: Name
    platform_version: Name
    configuration_sha256: Digest
    outcomes: dict[Name, Outcome]


class Signer(Wire):
    ed25519: Digest
    role: Literal["producer", "reviewer"]
    scopes: list[Scope] = Field(min_length=1)
    revoked: bool


class Policy(Wire):
    version: Literal["syndra-trust-v1"]
    campaign_sha256: Digest
    max_age_days: int = Field(ge=1, le=90)
    signers: dict[Name, Signer]
    # Supplied by the release custodian from independent checks.
    configurations: dict[Scope, dict[Name, Digest]]
    ci: dict[Scope, GitHubRun]
    heads: dict[Scope, Digest]


def instant(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp)


def signed_bytes(document: Wire) -> bytes:
    return canonical(document.model_dump(exclude={"signature"}))


def identity(document: Wire) -> str:
    return digest(canonical(document.model_dump()))


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "Repeated JSON member")
    return obj


def _forbidden(_):
    raise ValueError("Only integer quantities permitted")


def decode(raw: bytes):
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique,
        parse_float=_forbidden,
        parse_constant=_forbidden,
    )


def regular(path: Path, *, directory=False):
    info = path.lstat()
    require(
        not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and (
            stat.S_ISDIR(info.st_mode)
            if directory
            else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        ),
        "Requires private ordinary directory or single-link regular file",
    )


def read(path: Path, limit: int = 512_000) -> bytes:
    regular(path)
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    require(0 < len(content) <= limit, "Empty or oversized record")
    return content


def append(path: Path, data: bytes):
    # No replace, even after a crash. Never silently skip an incomplete entry.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    regular(path.parent, directory=True)
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def safe_label(label: str):
    require(
        not re.search(
            r"(?i)(?:gh[pousr]_|github_pat_|sk-|akia|eyj|password|secret|api_key|bearer|token=)",
            label,
        )
        and redact_diagnostic_text(label) == label,
        "Sensitive label refused",
    )


def validate_packet(manifest: Evidence, attachments: dict, expected: dict):
    require(canonical(manifest.contract) == canonical(expected), "Unexpected contract")
    require(
        set(manifest.attachments) == set(attachments) == set(expected["expected"]),
        "Incomplete attachment inventory",
    )
    safe_label(manifest.producer)
    require(instant(manifest.started) <= instant(manifest.finished), "Reversed times")
    if manifest.ci:
        require(manifest.ci.commit == expected["candidate"], "Wrong CI revision")
    if expected["gate"] == "matrix":
        require(
            manifest.ci and manifest.ci.workflow == ".github/workflows/ci.yml",
            "Installed matrix requires GitHub CI",
        )
    cells = {}
    for cell, cases in expected["expected"].items():
        data = attachments[cell].encode("utf-8")
        require(manifest.attachments[cell] == digest(data), "Changed attachment")
        observation = Observation.model_validate(decode(data))
        safe_label(observation.platform_version)
        require(
            observation.cell == cell and sorted(observation.outcomes) == sorted(cases),
            "Missing or unexpected cell or case",
        )
        for outcome in observation.outcomes.values():
            if outcome.status in {"PASS", "FAIL"}:
                require(
                    outcome.executions and outcome.record_sha256, "No observed case"
                )
            else:
                require(not outcome.executions, "Unexecuted case has execution count")
        cells[cell] = observation
    return cells


def receive(packet: Path, store: Path, expected: dict) -> str:
    """Copy only closed-schema inert records. No supplied path is ever opened."""
    regular(packet, directory=True)
    cells = expected["expected"]
    allowed = {"evidence.json", *(cell + ".json" for cell in cells)}
    for child in packet.iterdir():
        require(child.name in allowed, "Unexpected file, archive or directory")
    body = Evidence.model_validate(decode(read(packet / "evidence.json")))
    files = {cell: read(packet / (cell + ".json")).decode("utf-8") for cell in cells}
    validate_packet(body, files, expected)
    record = canonical({"evidence": body.model_dump(), "attachments": files})
    require(len(record) <= 2_000_000, "Oversized receipt")
    receipt = identity(body)
    append(store / "receipts" / (receipt + ".json"), record)
    return receipt
