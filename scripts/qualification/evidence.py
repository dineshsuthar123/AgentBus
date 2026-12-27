"""Validate machine reports using the original suites' enumerations and models."""

from __future__ import annotations

import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


CONTROL = (
    "daemon ready",
    "repository intelligence lifecycle passed",
    "tool lifecycle passed",
    "intelligence-guided replay passed",
    "index cancellation passed",
    "durable calculator passed",
    "exact tool approval passed",
    "traversal denial passed",
    "process timeout passed",
    "process cancellation passed",
    "local MCP invocation passed",
    "provider cancellation passed",
    "deterministic replay lifecycle passed",
    "index restart and repair passed",
)
VERDICT = "Syndra control-plane true offline acceptance: PASS"


def selected_cases(collection, paths):
    expected = []
    modules = set()
    for line in collection.splitlines():
        path, sep, case = line.partition("::")
        if not sep or path not in paths:
            continue
        modules.add(path)
        method, bracket, params = case.partition("[")
        *classes, test = method.split("::")
        classname = ".".join([path.removesuffix(".py").replace("/", "."), *classes])
        expected.append((classname, test + bracket + params))
    require(
        modules == set(paths) and expected and len(set(expected)) == len(expected),
        "Incomplete or duplicate collected tests",
    )
    return expected


def test_totals(path: Path, expected=None):
    suite = ET.parse(path).getroot()
    cases = list(suite.iter("testcase"))
    require(
        cases
        and all(
            not any(c.find(tag) is not None for tag in ("skipped", "error", "failure"))
            for c in cases
        ),
        "Missing, skipped or unsuccessful test",
    )
    identities = [(c.get("classname"), c.get("name")) for c in cases]
    require(
        all(module and name for module, name in identities)
        and len(set(identities)) == len(identities),
        "Missing or duplicate test identity",
    )
    if expected is not None:
        require(
            sorted(identities) == sorted(expected),
            "Selected tests differ from completed cases",
        )
    suites = list(suite.iter("testsuite"))
    require(
        sum(int(s.attrib["tests"]) for s in suites) == len(cases)
        and all(
            int(s.attrib[k]) == 0
            for s in suites
            for k in ("skipped", "errors", "failures")
        ),
        "Inconsistent test totals",
    )
    return len(cases)


def evaluation(payload, azure=False):
    from agentbus.evaluation.models import EvaluationRun
    from agentbus.evaluation.suites import builtin_suites

    run = EvaluationRun.model_validate(payload)
    suite = "release-azure-smoke" if azure else "core-offline"
    variant = "durable-azure" if azure else "durable-parallel-fake"
    expected = sorted(case.case_id for case in builtin_suites()[suite].cases)
    require(
        run.suite_id == suite
        and run.variant.variant_id == variant
        and run.passed
        and run.status == "completed"
        and not run.partial
        and run.completed_at
        and sorted(c.case_id for c in run.case_results) == expected
        and all(c.passed for c in run.case_results),
        "Incomplete or incorrect evaluation",
    )
    return {
        "cases": [
            {
                "id": c.case_id,
                "task": c.run_status,
                "verifier": c.verifier_passed,
                "reviewer": c.reviewer_approved,
                "trace": "NOT_RUN",
                "replay": "NOT_RUN",
            }
            for c in run.case_results
        ]
    }


def validate(gate, stdout, folder, sha, *, expected_cases=None):
    if gate in {"regressions", "restore"}:
        require(expected_cases, "Missing independently collected tests")
        return {"passed": test_totals(folder / "tests.xml", expected_cases)}
    if gate == "control":
        lines = stdout.splitlines()
        relevant = [
            line
            for line in lines
            if line.startswith(("acceptance:", "Syndra control-plane"))
        ]
        require(
            relevant == [*("acceptance: " + item for item in CONTROL), VERDICT]
            and lines[-1] == VERDICT,
            "Missing or out-of-order control acceptance evidence",
        )
        return {"checks": list(CONTROL)}
    if gate.startswith("enterprise-"):
        stage = gate.removeprefix("enterprise-")
        report = json.loads((folder / "enterprise/report.json").read_bytes())
        trials = report["trials"]
        expected = {"preflight": 0, "short": 5, "sustained": 1}[stage]
        require(
            report["candidate"] == sha
            and report["stage"] == stage
            and report["status"] == "PASS"
            and not report["reasons"]
            and report["inputs"]
            and report["duration_seconds"] > 0
            and len(trials) == expected
            and all(t["status"] == "PASS" for t in trials),
            "Enterprise campaign evidence incomplete",
        )
        return {"stage": stage, "passed_trials": len(trials)}
    if gate == "mediation":
        doc = json.loads((folder / "journey/result.json").read_bytes())
        require(
            doc["independently_verified"]
            and doc["boundary_refusals"]["revoked_agent_status"] == 401
            and doc["harness_commit"] == sha
            and len(set(doc["distinct_studio_reviewers"])) >= 2,
            "Mediation boundary or independent receipt missing",
        )
    elif gate in {"identity", "patroni", "kubernetes", "cells"}:
        doc = json.loads((folder / "evidence.json").read_bytes())
        if gate == "cells":
            require(
                all(
                    doc[key] is True
                    for key in (
                        "wrong_cell_credentials_denied",
                        "unknown_tenant_host_denied",
                        "west_healthy_during_east_outage",
                        "east_lockdown_persisted_after_restart",
                    )
                )
                and all(
                    doc["images"][key]["revision"] == sha for key in ("api", "studio")
                ),
                "Invalid cell isolation or image provenance",
            )
        else:
            require(doc["source_commit"] == sha, "Wrong service revision")
            if gate == "patroni":
                require(expected_cases, "Missing Patroni collection")
                test_totals(folder / "tests.xml", expected_cases)
                require(
                    doc["observed"]["primary_loss_after_ack_and_target_response_loss"][
                        "target_calls"
                    ]
                    == 1
                    and doc["observed"][
                        "dcs_isolated_application_reachable_former_primary"
                    ],
                    "Missing promotion or fencing evidence",
                )
            elif gate == "identity":
                require(
                    all(
                        doc[k] is True
                        for k in ("saml_round_trip", "signed_in", "logout")
                    ),
                    "Missing SAML browser evidence",
                )
            else:
                require(
                    doc["old_database_secret_rejected"] is True
                    and doc["verified_workload_survived_restarts"] is True
                    and doc["restore"],
                    "Missing rotation, recovery or restore",
                )
    else:
        doc = json.loads(stdout)
        if gate == "evaluation":
            require(doc["agentbus_commit_sha"] == sha, "Mismatched evaluation revision")
            return evaluation(doc)
        if gate in ("product", "rc", "beta"):
            from agentbus.product.acceptance import (
                AcceptanceKind,
                acceptance_step_names,
            )

            expected = acceptance_step_names(AcceptanceKind[gate.upper()])
            runs = doc["runs"] if gate == "product" else [doc]
            require(
                doc["ok"] is True
                and len(runs) == (2 if gate == "product" else 1)
                and all(
                    run["ok"] is True
                    and tuple(step["name"] for step in run["steps"]) == expected
                    and all(step["status"] == "passed" for step in run["steps"])
                    for run in runs
                ),
                "Missing or failed installation steps",
            )
            return {"steps": expected, "runs": len(runs)}
        if gate == "release":
            from agentbus.product.release_check import release_check_commands

            expected = [
                "version-consistency",
                "migration-compatibility",
                "release-files",
                "documentation-links",
                "security-audit",
                "git-cleanliness",
                "git-untracked",
            ]
            expected.extend(
                spec.gate_id
                for spec in release_check_commands("fast", Path.cwd(), folder)
            )
            require(
                doc["ok"] is True
                and [x["id"] for x in doc["gates"]] == expected
                and all(x["status"] == "passed" for x in doc["gates"]),
                "Release warning or incomplete gates",
            )
        elif gate == "wheel":
            require(
                doc["status"] == "PASS"
                and doc["repository_pythonpath_used"] is False
                and doc["evaluation"].startswith("Evaluation run:"),
                "Invalid installed-wheel proof",
            )
        elif gate == "distribution":
            require(
                doc["status"] == "PASS"
                and doc["wheel_files"] > 0
                and doc["sdist_files"] > 0
                and doc["studio_assets_verified"] > 0,
                "Incomplete distribution",
            )
        elif gate == "provenance":
            require(
                doc["commit"] == sha
                and doc["source_ref"] == "refs/heads/main"
                and doc["verified_sha256"]
                and doc["tracked_checkout_checked"] is True
                and doc["workflow_conclusion"] == "success"
                and doc["fresh_installed_wheel"]["status"]
                == doc["enterprise_installed"]["status"]
                == "PASS",
                "Incomplete delivery verification",
            )
        elif gate in {"azure", "azure-padding"}:
            if gate == "azure-padding":
                import hashlib

                from .corpus import PY
                from .padding import MUTATIONS, RUNTIME_TOKENS, TASK

                live = folder / "live"
                require((live / "outcome.json").is_file(), "Missing live outcome")
                require(
                    doc == json.loads((live / "outcome.json").read_bytes())
                    and doc["task"] == TASK
                    and doc["commit"] == PY[1]
                    and doc["run_id"]
                    and doc["attempts"] == 1
                    and doc["outcome"] == "succeeded"
                    and doc["verifier"] is True
                    and doc["reviewer"] is True
                    and doc["verified_command"]
                    in (
                        ["python", "-m", "pytest"],
                        ["python", "-B", "-m", "pytest", "-p", "no:cacheprovider"],
                    )
                    and type(doc["verifier_exit"]) is int
                    and doc["verifier_exit"] == 0
                    and doc["quality"] == "PASS"
                    and doc["mutations"] == list(MUTATIONS)
                    and doc["diff_sha256"]
                    == hashlib.sha256(
                        (live / "candidate.diff").read_bytes()
                    ).hexdigest()
                    and doc["baseline"] == test_totals(live / "baseline.xml")
                    and doc["targeted"] == test_totals(live / "targeted.xml")
                    and doc["full"]
                    == test_totals(live / "after.xml")
                    == doc["baseline"] + doc["targeted"],
                    "Missing independent candidate evidence",
                )
                limit = RUNTIME_TOKENS
            else:
                require(
                    [c["id"] for c in doc["cases"]] == ["release-azure-calculator"]
                    and all(
                        c["task"] == "succeeded"
                        and c["verifier"] is True
                        and c["reviewer"] is True
                        for c in doc["cases"]
                    ),
                    "Missing Azure smoke case",
                )
                from agentbus.evaluation.suites import CALCULATOR_LIMITS

                limit = CALCULATOR_LIMITS["max_tokens"]
            from .azure_budget import PIN, Ledger, digest, encode, reviewed
            from .azure_campaign import CAMPAIGN_PIN
            from .live import check_fit
            from .live_capture import validate_capture
            from .live_cases import contract

            budget = reviewed(
                "padding" if gate == "azure-padding" else "release-azure-calculator"
            )
            check_fit(budget)
            require(
                doc["status"] == "PASS"
                and doc["attempts"] == 1
                and doc["case"] == budget.case
                and doc["case_contract_sha256"] == digest(encode(contract(budget.case)))
                and doc["campaign_sha256"] == os.environ[CAMPAIGN_PIN]
                and doc["approval_id"] == budget.approval_id
                and doc["allocated_nano_usd"] == budget.authorized_nano_usd
                and doc["quality"] == "PASS"
                and doc["provider"] == "azure"
                and doc["deployment"]
                == os.environ["AZURE_OPENAI_DEFAULT_DEPLOYMENT"]
                == budget.routes["default"].deployment
                and doc["source_sha"] == sha == budget.source_sha
                and doc["wheel_sha256"] == budget.wheel_sha256
                and doc["budget_sha256"] == os.environ[PIN]
                and type(doc["reported_tokens"]) is int
                and 0 < doc["reported_tokens"] <= limit,
                "Missing Azure usage or invalid budget",
            )
            live = folder / "live"
            Ledger(live, os.environ["AZURE_OPENAI_ENDPOINT"], budget).verify(doc)
            validate_capture(live, doc)
            return doc
        elif gate == "corpus":
            import hashlib

            from .corpus import CASES, benchmark
            from .padding import MUTATIONS

            require(
                doc["status"] == "PASS" and sorted(doc["cases"]) == sorted(CASES),
                "Incomplete corpus calibration",
            )
            for name, row in doc["cases"].items():
                root = folder / "corpus" / name
                spec = benchmark(name)
                require(
                    row["oracle"] == "PASS"
                    and row["baseline"] > 0
                    and row["regression"] >= row["baseline"]
                    and row["attempts"] == 1
                    and row["case"]["commit_sha"] == spec.commit_sha
                    and row["case"]["task"]["prompt"] == spec.task.prompt
                    and row["independent_decision"]
                    == ("REJECT" if name == "reject" else "ACCEPT")
                    and json.loads((root / "summary.json").read_bytes()) == row
                    and hashlib.sha256(
                        (root / "candidate.diff").read_bytes()
                    ).hexdigest()
                    == row["diff_sha256"],
                    "Missing or mismatched corpus evidence",
                )
            require(
                doc["cases"]["padding"]["mutant_failures"]
                == doc["cases"]["padding"]["targeted"]
                == 4
                and doc["cases"]["padding"]["mutations"] == list(MUTATIONS)
                and doc["cases"]["recovery"]["invocations"] == 1
                and doc["cases"]["recovery"]["trace_objects_verified"] > 0,
                "Missing independent proof",
            )
            return doc
        else:
            raise ValueError("Unknown evidence type")
    return {"validated": gate}
