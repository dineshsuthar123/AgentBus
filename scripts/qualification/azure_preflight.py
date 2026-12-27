"""Offline sizing rehearsal using the real SDK, deterministic fixture and a mock HTTP transport."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import platform
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from agentbus.evaluation.benchmarks import RealRepositoryManager
from agentbus.evaluation.suites import (
    CALCULATOR_CASE,
    CALCULATOR_FRAMING,
    CALCULATOR_LIMITS,
    CALCULATOR_OUTPUT,
    CALCULATOR_WIRE_BYTES,
    release_azure_smoke_suite,
)
from agentbus.models.azure_schema import (
    AzurePlannerOutputWire,
    AzurePlanStepWire,
    AzureReviewerOutputWire,
)
from agentbus.security.redaction import safe_child_environment

from .azure_budget import Budget, Ledger, digest, persist
from .corpus import benchmark
from .evidence import require
from .live import bounded_transport, calculator, check_fit, configuration
from .live_capture import capture, files
from .padding import TASK, execute

ENDPOINT = "https://offline.openai.azure.com/openai/v1/"


# A serialized newline next to the calibration fixture's top-level pytest
# decorator is email-shaped. Keep the original calibration and secret filter
# intact. Use separately discoverable examples for the offline SDK rehearsal.
PADDING_TESTS = r"""import base64
from itsdangerous.encoding import base64_decode, base64_encode


def check_round_trip(value):
    raw = value.encode("utf-8") if isinstance(value, str) else value
    padded = base64.urlsafe_b64encode(raw)
    assert padded.endswith(b"=")
    encoded = base64_encode(value)
    assert encoded == padded.rstrip(b"=")
    assert base64_decode(encoded) == raw
    assert base64_decode(padded.decode("ascii")) == raw


def test_plus():
    check_round_trip(b"\xfb")


def test_slash():
    check_round_trip(b"\xff\xff")


def test_unicode():
    check_round_trip("\U0001f984")


def test_ascii():
    check_round_trip("ab")
"""


def proposal(case="padding"):
    """Conditional spending limits for review. Never valid authorization."""

    def route(alias, model, version, context=400_000):
        return {
            "deployment": "agentbus-" + alias,
            "model": model,
            "version": version,
            "response_model": f"{model}-{version}",
            "region": "southeastasia",
            "sku": "GlobalStandard",
            "context_limit": context,
            "input_limit": context - 128_000,
            "output_limit": 128_000,
            "output_parameter": "max_output_tokens",
        }

    reviewer = route("reviewer", "gpt-5.4-mini", "2026-03-17")
    return Budget(
        version="syndra.azure-budget.v2",
        case=case,
        system=platform.system(),
        host_sha256=digest(platform.node().encode()),
        utf8_mode=sys.flags.utf8_mode,
        endpoint_sha256=digest(ENDPOINT.encode()),
        source_sha="0" * 40,
        wheel_sha256="0" * 64,
        api_mode="responses",
        routes={
            "default": reviewer,
            "planner": route("planner", "gpt-5.4", "2026-03-05", 1_050_000),
            "coder": route("coder", "gpt-5.3-codex", "2026-02-24"),
            "reviewer": reviewer,
            "summarizer": reviewer,
        },
        request_limit=CALCULATOR_LIMITS["max_requests"]
        if case == CALCULATOR_CASE
        else 8,
        logical_tokens=CALCULATOR_LIMITS["max_tokens"]
        if case == CALCULATOR_CASE
        else None,
        wire_bytes=CALCULATOR_WIRE_BYTES if case == CALCULATOR_CASE else 44_000,
        framing_tokens=CALCULATOR_FRAMING if case == CALCULATOR_CASE else 4_000,
        generation_tokens=CALCULATOR_OUTPUT if case == CALCULATOR_CASE else 4096,
        rates_nano_usd={
            "input": 4000,
            "cached_input": 4000,
            "output": 20000,
            "reasoning": 20000,
        },
        authorized_nano_usd=2_560_000_000,
        deployment_record_sha256="0" * 64,
        text_only_contract_sha256="0" * 64,
        approval_id="offline-only",
        expires=datetime(2000, 1, 1, tzinfo=UTC),
    )


def scripted_plan(task=TASK, paths=None):
    paths = paths or ["tests/test_padding.py"]
    caps = (
        ["filesystem.write"]
        if len(paths) > 1
        else ["filesystem.create", "filesystem.write"]
    )
    step = AzurePlanStepWire(
        id="step-1",
        title="Add subtraction" if len(paths) > 1 else "Add encoding coverage",
        description=task,
        risk="low",
        execution_kind="implementation",
        assigned_role="coder",
        maximum_attempts=1,
        expected_outputs=paths,
        dependencies=[],
        done_criteria=["Targeted and full pytest pass."],
        required_capabilities=caps,
        targeted_files=paths,
        targeted_symbols=None,
        proposed_tests=paths[-1:],
        expected_impacted_components=None,
        architecture_constraints=None,
    )
    plan = AzurePlannerOutputWire(
        goal=task,
        steps=[step],
        test_strategy="pytest",
        done_criteria=["Tests pass."],
        targeted_files=paths,
        targeted_symbols=None,
        proposed_tests=paths[-1:],
        expected_impacted_components=None,
        architecture_constraints=None,
        intelligence_snapshot_id=None,
        intelligence_context_hash=None,
        intelligence_warnings=None,
        intelligence_scope_validated=None,
    )
    return plan.model_dump(mode="json")


def responder(budget):
    import httpx

    if budget.case == CALCULATOR_CASE:
        case = release_azure_smoke_suite().cases[0]
        task = case.task_prompt
        edits = {
            "calculator.py": "def add(left, right):\n    return left + right\n\n\ndef subtract(left, right):\n    return left - right\n",
            "test_calculator.py": "from calculator import add, subtract\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\ndef test_subtract():\n    assert subtract(7, 2) == 5\n",
        }
    else:
        task = TASK
        edits = {"tests/test_padding.py": PADDING_TESTS}
    writes = iter(
        [
            *[
                {
                    "action": "tool_call",
                    "tool_call": {
                        "tool_name": "filesystem.write",
                        "arguments_json": json.dumps(
                            {"path": path, "content": content}
                        ),
                        "expected_capabilities": ["filesystem.write"]
                        if budget.case == CALCULATOR_CASE
                        else ["filesystem.write", "filesystem.create"],
                        "timeout_seconds": None,
                        "invocation_revision": 1,
                        "idempotency_key": f"fixture-{i}",
                    },
                    "summary": None,
                }
                for i, (path, content) in enumerate(edits.items())
            ],
            {
                "action": "finish",
                "tool_call": None,
                "summary": "Implemented subtraction and tests."
                if budget.case == CALCULATOR_CASE
                else "Added encoding tests.",
            },
        ]
    )

    def send(request):
        number, role = request.extensions["syndra_reservation"]
        route = budget.routes[role]
        if role == "planner":
            data = scripted_plan(task, list(edits))
        elif role == "coder":
            data = next(writes)
        else:
            require(role == "reviewer", "Unexpected model role")
            data = AzureReviewerOutputWire(
                approved=True,
                issues=[],
                summary="Scripted approval for sizing only.",
                required_fixes=[],
                unplanned_affected_components=[],
                missing_tests=[],
                boundary_violations=[],
                index_uncertainty=[],
            ).model_dump()
        text = json.dumps(data)
        require(
            len(text.encode()) <= budget.generation_tokens, "Scripted output too large"
        )
        # Synthetic counts exercise accounting. They are neither measured usage
        # nor a prediction of hidden reasoning or model-dependent tokenization.
        incoming, outgoing = len(request.content) // 3, len(text.encode())
        return httpx.Response(
            200,
            json={
                "id": f"resp_test{number}",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": route.response_model,
                "output": [
                    {
                        "id": f"msg_{number}",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": text, "annotations": []}
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": incoming,
                    "output_tokens": outgoing,
                    "total_tokens": incoming + outgoing,
                },
            },
        )

    return send


def run(target, private, *, wheel=None, case="padding"):
    import httpx
    import openai

    target.mkdir(parents=True, exist_ok=False)
    private.mkdir(parents=True, mode=0o700, exist_ok=False)
    draft = proposal(case)
    check_fit(draft)
    persist(target / "draft.json", draft.model_dump(mode="json"))
    budget = draft.model_copy(update={"expires": datetime.max.replace(tzinfo=UTC)})
    ledger = Ledger(target, ENDPOINT, budget)
    facts = {
        "kind": "offline-sdk-sizing",
        "wheel_sha256": wheel,
        "openai": openai.__version__,
        "httpx": httpx.__version__,
        "worst_case_nano_usd_if_verified": budget.request_limit * budget.nano_usd,
        "actual_paid_calls": 0,
        "actual_cost_usd": 0,
        "live_acceptance": "BLOCKED",
        "model_and_review": "scripted",
        "usage": "synthetic",
        "status": "FAIL",
    }
    manager = RealRepositoryManager()
    try:
        source = manager.clone(benchmark("padding")) if case == "padding" else None
        environment = {
            **{
                key: value
                for key, value in safe_child_environment().items()
                if not key.upper().startswith(
                    ("AZURE_", "OPENAI_", "SYNDRA_", "AGENTBUS_")
                )
            },
            "AZURE_OPENAI_API_KEY": "offline-fixture",
            "AZURE_OPENAI_ENDPOINT": ENDPOINT,
            **{
                f"AZURE_OPENAI_{k.upper()}_DEPLOYMENT": r.deployment
                for k, r in budget.routes.items()
            },
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(RealRepositoryManager, "clone", return_value=source),
            patch.object(
                httpx,
                "HTTPTransport",
                return_value=httpx.MockTransport(responder(budget)),
            ),
            patch.object(
                socket.socket, "connect", side_effect=AssertionError("Offline provider")
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            try:
                with bounded_transport(ledger, configuration(budget)):
                    if case == CALCULATOR_CASE:
                        calculator(private, ledger, facts)
                    else:
                        execute(target, ledger, private, facts)
            finally:
                capture(private, target, facts, private_source=True)
        facts.update(ledger.summary())
        ledger.verify(facts)
        for row in facts.get("cases", []):
            row.update(trace=facts["trace"], replay=facts["replay"])
        require(
            facts["trace"] == facts["replay"] == "PASS",
            "Offline rehearsal did not replay",
        )
        facts["status"] = "PASS"
        return facts
    finally:
        facts.update(ledger.summary())
        persist(target / "outcome.json", facts)
        persist(target / "inventory.json", files(target))
        manager.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--private", type=Path, required=True)
    parser.add_argument(
        "--case", choices=["padding", CALCULATOR_CASE], default="padding"
    )
    args = parser.parse_args()
    print(
        json.dumps(run(args.output.resolve(), args.private.resolve(), case=args.case))
    )
