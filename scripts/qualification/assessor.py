"""Assemble an inert, candidate-bound handoff for an independent assessor."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

from . import __main__ as runner
from .assessment import candidate
from .external import (
    CASES,
    Evidence,
    Observation,
    Policy,
    Review,
    append,
    canonical,
    contract,
    digest,
)
from .inventory import ROOT, inventory

# Reproducer references, never executed or credited by this exporter.
REPRODUCERS = {
    "local-trust": [
        "tests/test_shell_clients.py",
        "tests/test_shell_continuity.py",
        "tests/test_control_submissions.py",
        "tests/test_cancellation_race_matrix.py",
        "tests/test_qualification_restore.py",
    ],
    "evidence": [
        "tests/test_enterprise_candidate_verification.py",
        "tests/test_qualification_assessment.py",
        "tests/test_qualification_staging.py",
    ],
    "enterprise-postgres": [
        "tests/enterprise/test_action_recovery.py",
        "tests/enterprise/test_audit_merkle.py",
        "tests/enterprise/test_audit_inventory.py",
        "tests/enterprise/test_recovery_gate.py",
        "tests/enterprise/test_dispatch_entitlements.py",
        "tests/enterprise/test_commercial_billing.py",
    ],
}
GUIDES = [
    "docs/qualification/security.md",
    "docs/qualification/operations.md",
    "docs/qualification/staging.md",
    "docs/qualification/assessment.md",
    "docs/terminal-acceptance.md",
    "docs/qualification/enterprise-lab.md",
    "scripts/qualification/campaign.json",
]


def build(state, catalog, root: Path) -> dict[str, bytes]:
    inputs = state["inputs"]
    documents = {f"guides/{Path(p).name}": (root / p).read_bytes() for p in GUIDES}
    for profile in runner.CAMPAIGN["profiles"]:
        for gate in CASES:
            if profile in runner.GATES[gate]["profiles"]:
                expected = contract(profile, gate, state, catalog["capabilities"])
                documents[f"contracts/{profile}-{gate}.json"] = canonical(expected)
    for model in (Observation, Review, Policy, Evidence):
        documents[f"schema/{model.__name__}.json"] = canonical(
            model.model_json_schema()
        )
    documents["assertions.json"] = canonical(
        {
            "assertions": catalog["assertions"],
            "discovery": [
                {
                    k: row[k]
                    for k in (
                        "operation_id",
                        "requirements",
                        "interface",
                        "permission",
                        "profiles",
                        "implementation",
                        "tests",
                    )
                }
                for row in catalog["capabilities"]
            ],
        }
    )
    documents["reproducers.json"] = canonical(
        {
            group: {name: digest((root / name).read_bytes()) for name in tests}
            for group, tests in REPRODUCERS.items()
        }
    )
    documents["review.json"] = canonical(
        {
            "version": "syndra-assessor-kit-v1",
            "state": "BLOCKED",
            "source": inputs["source"],
            "campaign_sha256": state["identity"],
            "artifacts": inputs["artifacts"],
            "configuration_sha256": inputs["config_sha256"],
            "files": {p: digest(data) for p, data in documents.items()},
        }
    )
    return documents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if Path.cwd().resolve() != ROOT or not __debug__:
        parser.error("Run at repository root with assertions enabled")
    try:
        state = candidate(args.campaign, args.dist, runner)
        catalog = inventory(state["inputs"]["source"], {}, runner.GATES)
        documents = build(state, catalog, ROOT)
        if candidate(args.campaign, args.dist, runner) != state:
            raise ValueError("Campaign changed during export")
        args.output.mkdir(mode=0o700, parents=True)
        for name, raw in documents.items():
            append(args.output / name, raw)
        print("Independent review required", digest(documents["review.json"]))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        parser.error(f"Handoff refused ({type(exc).__name__})")


if __name__ == "__main__":
    main()
