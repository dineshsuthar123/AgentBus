from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scripts.qualification import __main__ as campaign
from scripts.qualification.corpus import CASES, benchmark, review_diff
from scripts.qualification.evidence import CONTROL, VERDICT, selected_cases, validate
from scripts.qualification.inventory import (
    _children,
    _enterprise_cli,
    _routes,
    decision,
)
from scripts.qualification.live import Ledger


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


def test_live_reservation_is_durable_bounded_and_destination_bound(tmp_path):
    url = "https://example.openai.azure.com"
    ledger = Ledger(tmp_path, url, "approved")
    request = SimpleNamespace(
        method="POST", url=url + "/openai/v1/responses", content=b'{"model":"other"}'
    )
    with pytest.raises(ValueError):
        ledger.reserve(request)
    request.content = b'{"model":"approved"}'
    for _ in range(8):
        ledger.reserve(request)
    assert len(list(tmp_path.glob("*.json"))) == 8
    assert ledger.summary()["reserved_usd"] == 2.56
    with pytest.raises(ValueError):
        ledger.reserve(request)
    with pytest.raises(ValueError):
        Ledger(tmp_path, "https://example.openai.azure.com.invalid", "approved")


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
    model = "demo"
    monkeypatch.setenv("AZURE_OPENAI_DEFAULT_DEPLOYMENT", model)
    usage = {"requests": 1, "reserved_usd": 0.32, "reserved_tokens": 16000}
    report = {
        "status": "PASS",
        "provider": "azure",
        "deployment": model,
        "reported_tokens": 44,
        "cases": [
            {
                "id": "release-azure-calculator",
                "task": "succeeded",
                "reviewer": True,
                "verifier": True,
            }
        ],
        **usage,
    }

    def check(data):
        return validate("azure", json.dumps(data), tmp_path, "a" * 40)

    with pytest.raises(ValueError):
        check(report)
    path = tmp_path / "live"
    path.mkdir()
    (path / "request-1.json").write_text(json.dumps(usage))
    assert check(report)["requests"] == 1
    for key, bad in (
        ("requests", True),
        ("cases", []),
        ("deployment", "other"),
        ("reported_tokens", 0),
        ("reserved_tokens", 15000),
        ("reserved_usd", -1),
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
