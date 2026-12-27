from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from scripts.qualification import __main__ as campaign
from scripts.qualification.azure_budget import Ledger, persist
from scripts.qualification.azure_preflight import ENDPOINT, proposal
from scripts.qualification.corpus import CASES, benchmark, review_diff
from scripts.qualification.evidence import CONTROL, VERDICT, selected_cases, validate
from scripts.qualification.inventory import (
    _children,
    _enterprise_cli,
    _routes,
    decision,
)
from scripts.qualification.live_capture import files


@pytest.mark.parametrize(
    "status", ["FAIL", "BLOCKED", "NOT_RUN", "NOT_APPLICABLE", "skipped", None]
)
def test_no_missing_or_skipped_required_gate_can_pass(status):
    assert decision(["PASS", status]) != "PASS"
    assert decision([]) == "BLOCKED"


def test_inventory_covers_nested_and_enterprise_operations():
    from agentbus.eval import build_parser
    from agentbus.shell.catalogue import COMMANDS

    paths = dict(_children(build_parser(), "syndra evaluate", "agentbus.eval:main"))
    assert "syndra evaluate baseline compare" in paths
    assert "python -m agentbus.enterprise bind-oidc" in set(_enterprise_cli())
    assert {entry.name for entry in COMMANDS} >= {"cli evaluate", "enterprise-cli"}
    paths = {route for _, route, _, _ in _routes()}
    assert {"POST /api/v1/runs", "POST /v1/runtime/jobs"} <= paths
    assert set(campaign.GATES) >= {
        "matrix",
        "wheel",
        "evaluation",
        "identity",
        "mediation",
        "enterprise-short",
        "production",
        "capacity",
        "assurance",
        "fleet",
        "provenance",
    }


@pytest.mark.parametrize("payload", [{}, {"passed": True}, {"status": "PASS"}])
@pytest.mark.parametrize(
    "gate",
    [
        "product",
        "rc",
        "evaluation",
        "release",
        "provenance",
        "azure",
        "azure-padding",
        "corpus",
    ],
)
def test_gate_rejects_incomplete_zero_exit_output(payload, gate, tmp_path):
    with pytest.raises((KeyError, ValueError)):
        validate(gate, json.dumps(payload), tmp_path, "0" * 40)


def test_junit_requires_positive_results(tmp_path):
    xml = tmp_path / "tests.xml"
    for tag in ("skipped", "failure", "error"):
        xml.write_text(
            f'<testsuite tests="1" errors="0" failures="0" skipped="0">'
            f"<testcase><{tag}/></testcase></testsuite>"
        )
        with pytest.raises(ValueError):
            validate("regressions", "", tmp_path, "0" * 40)


def control_log(items):
    return "\n".join([*("acceptance: " + k for k in items), VERDICT])


@pytest.mark.parametrize(
    "items", [(), CONTROL[1:], CONTROL[::-1], CONTROL + CONTROL[-1:]]
)
def test_control_needs_each_checkpoint_in_order(items, tmp_path):
    with pytest.raises(ValueError):
        validate("control", control_log(items), tmp_path, "a" * 40)


def test_junit_binds_exact_test_inventory(tmp_path):
    path = "tests/test_scope.py"
    expected = selected_cases(f"{path}::test_a\n{path}::test_b", [path])
    with pytest.raises(ValueError):
        selected_cases(f"{path}::test_a", [path, "tests/test_other.py"])
    for names in (["test_a"], ["test_a", "test_a"], ["test_a", "test_extra"]):
        cases = "".join(
            f'<testcase classname="tests.test_scope" name="{n}"/>' for n in names
        )
        (tmp_path / "tests.xml").write_text(
            f'<testsuite tests="{len(names)}" errors="0" failures="0" '
            f'skipped="0">{cases}</testsuite>'
        )
        with pytest.raises(ValueError):
            validate("regressions", "", tmp_path, "a" * 40, expected_cases=expected)


def test_paid_authorization_spent_before_dispatch(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    def reserve(index):
        try:
            campaign.reserve_azure(tmp_path, str(index))
        except FileExistsError:
            return False
        return True

    with ThreadPoolExecutor(4) as executor:
        assert sum(executor.map(reserve, range(8))) == 1
    assert not reserve(9)


def test_resume_requires_artifact_and_identity(tmp_path, monkeypatch):
    inputs = {"source": {"sha": "a" * 40, "clean": True}, "artifacts": {}}
    args = SimpleNamespace(
        output=tmp_path,
        resume=False,
        gate=["control"],
        lab=False,
        authorize_azure=False,
        dist=None,
        service=None,
        studio=None,
    )
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(
            stdout=control_log(CONTROL).encode(), stderr=b"", returncode=0
        )

    monkeypatch.setattr(campaign, "inventory", lambda *_: {})
    monkeypatch.setattr(campaign, "snapshot", lambda _: inputs)
    monkeypatch.setattr(campaign.subprocess, "run", run)
    assert campaign.run(args, inputs) == 0
    args.resume = True
    assert campaign.run(args, inputs) == 0
    assert len(calls) == 1
    next(tmp_path.glob("control/*/result.json")).write_text("{}")
    assert campaign.run(args, inputs) == 0
    assert len(calls) == 2
    with pytest.raises(ValueError, match="Inputs changed"):
        campaign.run(args, {**inputs, "artifacts": {"wheel": "changed"}})


def _active_budget(**values):
    return proposal().model_copy(
        update={"expires": datetime.max.replace(tzinfo=UTC), **values}
    )


def _request(role, budget, **extra):
    route = budget.routes[role]
    body = {
        "store": False,
        "model": route.deployment,
        "input": "hello",
        "max_output_tokens": budget.generation_tokens,
        **extra,
    }
    return SimpleNamespace(
        method="POST",
        url=ENDPOINT + "responses",
        content=json.dumps(body).encode(),
        extensions={},
    )


def test_live_reservation_is_durable_bounded_and_destination_bound(tmp_path):
    budget = _active_budget()
    ledger = Ledger(tmp_path, ENDPOINT, budget)
    for fields in (
        {"model": "other"},
        {"max_output_tokens": 99999},
        {"input": "x" * 44000},
        {"tools": []},
        {"previous_response_id": "external"},
        {"instructions": "large" * 10000},
        {"store": True},
    ):
        with pytest.raises(ValueError):
            ledger.reserve(_request("coder", budget, **fields), "coder")
    for _ in range(8):
        ledger.reserve(_request("coder", budget), "coder")
    assert len(list(tmp_path.glob("*.json"))) == 8
    assert ledger.summary()["reserved_nano_usd"] == 2_191_360_000
    assert ledger.summary()["unreconciled"] == 8
    with pytest.raises(ValueError):
        Ledger(tmp_path, ENDPOINT, budget).reserve(_request("coder", budget), "coder")
    with pytest.raises(ValueError):
        Ledger(tmp_path, "https://example.openai.azure.com.invalid", budget)


def test_oracles_reject_noop_irrelevant_and_weakened_candidates():
    for name in CASES:
        spec = benchmark(name)
        assert len(spec.commit_sha) == 40 and spec.setup_command == []
        for changed in ([], ["unrelated.py"]):
            with pytest.raises(ValueError):
                review_diff(name, changed, "")
    with pytest.raises(ValueError, match="weakening"):
        review_diff("padding", ["tests/test_padding.py"], "-assert correct")


def test_azure_requires_full_receipts_and_first_attempt_outcome(tmp_path, monkeypatch):
    from scripts.qualification.azure_budget import digest, encode
    from scripts.qualification.live_cases import contract

    budget = proposal("release-azure-calculator").model_copy(
        update={"expires": datetime.max.replace(tzinfo=UTC), "source_sha": "a" * 40}
    )
    monkeypatch.setenv("SYNDRA_AZURE_CAMPAIGN_SHA256", "2" * 64)
    monkeypatch.setattr(
        "scripts.qualification.azure_budget.reviewed", lambda case: budget
    )
    model = budget.routes["default"].deployment
    monkeypatch.setenv("AZURE_OPENAI_DEFAULT_DEPLOYMENT", model)
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("SYNDRA_AZURE_REVIEWED_SHA256", "1" * 64)
    path = tmp_path / "live"
    path.mkdir()
    ledger = Ledger(path, ENDPOINT, budget)
    for role in ("planner", "coder", "reviewer"):
        req = _request(role, budget)
        ledger.reserve(req, role)
        route = budget.routes[role]
        ledger.record(
            SimpleNamespace(
                status_code=200,
                read=lambda: None,
                request=req,
                json=lambda route=route: {
                    "model": f"{route.model}-{route.version}",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 40,
                        "output_tokens": 4,
                        "total_tokens": 44,
                    },
                },
            )
        )
    report = {
        "status": "PASS",
        "provider": "azure",
        "attempts": 1,
        "case": budget.case,
        "quality": "PASS",
        "case_contract_sha256": digest(encode(contract(budget.case))),
        "campaign_sha256": "2" * 64,
        "approval_id": budget.approval_id,
        "allocated_nano_usd": budget.authorized_nano_usd,
        "deployment": model,
        "reported_tokens": 132,
        "wheel_sha256": budget.wheel_sha256,
        "source_sha": "a" * 40,
        "budget_sha256": "1" * 64,
        "run_id": "test",
        "trace": "PASS",
        "replay": "PASS",
        "cases": [
            {
                "id": "release-azure-calculator",
                "task": "succeeded",
                "reviewer": True,
                "verifier": True,
            }
        ],
        **ledger.summary(),
    }

    def check(data):
        return validate("azure", json.dumps(data), tmp_path, "a" * 40)

    with pytest.raises((ValueError, FileNotFoundError)):
        check(report)
    persist(path / "outcome.json", report)
    persist(
        path / "history.json",
        {
            "run": {"run_id": "test", "status": "succeeded"},
            "tasks": [1],
            "attempts": [1],
        },
    )
    persist(path / "invocations.json", [1])
    persist(
        path / "trace.json",
        {"integrity": {"run_id": "test", "valid": True, "protocol_drift": []}},
    )
    persist(
        path / "replay.json",
        {
            "provider_calls": 0,
            "network_calls": 0,
            "status": "PASS",
            "scope": "recorded-orchestration-v1",
            "verified_spans": 1,
            "source": "test",
            "session": "succeeded",
            "process_dispatches": 0,
            "missing_inputs": 0,
        },
    )
    persist(path / "inventory.json", files(path))
    assert check(report)["requests"] == 3
    for key, bad in (
        ("campaign_sha256", "3" * 64),
        ("case_contract_sha256", "0" * 64),
        ("requests", True),
        ("cases", []),
        ("deployment", "other"),
        ("reported_tokens", 0),
        ("reserved_tokens", 15000),
        ("reserved_nano_usd", -1),
        ("wire_reported_tokens", 133),
        ("unreconciled", 1),
        ("trace", "NOT_RUN"),
    ):
        with pytest.raises(ValueError):
            check({**report, key: bad})


def test_paid_modes_cannot_share_one_authorization(tmp_path):
    args = SimpleNamespace(
        output=tmp_path, resume=False, gate=["azure", "azure-padding"]
    )
    with pytest.raises(ValueError, match="One paid"):
        campaign.run(args, {"source": {"clean": True}})


def test_padding_mutation_oracle_rejects_surviving_mutant_and_restores_source(
    tmp_path, monkeypatch
):
    from scripts.qualification import padding

    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests/test_padding.py").write_text("def test_empty(): pass")
    encoder = root / "src/itsdangerous/encoding.py"
    encoder.parent.mkdir(parents=True)
    original = (
        b"\n".join(
            before
            for before, _ in padding.MUTATIONS.values()
            if before != b'.rstrip(b"=")'
        )
        + b'.rstrip(b"=")'
    )
    encoder.write_bytes(original)
    monkeypatch.setattr(
        padding, "python_tests", lambda root, path, *extra: 1 if extra else 11
    )
    monkeypatch.setattr(padding, "command", lambda *a, **kw: "1 passed")
    with pytest.raises(ValueError, match="Mutation"):
        padding.grade(root, tmp_path, 10)
    assert encoder.read_bytes() == original


def test_padding_oracle_requires_reviewed_candidate(tmp_path):
    from scripts.qualification.padding import grade

    with pytest.raises(ValueError, match="Missing test file"):
        grade(tmp_path, tmp_path, 5)
