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
from agentbus.models.azure_schema import (
    AzurePlannerOutputWire,
    AzurePlanStepWire,
    AzureReviewerOutputWire,
)
from agentbus.security.redaction import safe_child_environment

from .azure_budget import Budget, Ledger, digest, persist
from .corpus import PADDING, benchmark
from .evidence import require
from .live import bounded_transport, configuration
from .live_capture import capture, files
from .padding import TASK, execute

ENDPOINT = "https://offline.openai.azure.com/openai/v1/"


def proposal():
    """Conditional spending limits for review. Never valid authorization."""

    def route(alias, model, version, context=400_000):
        return {
            "deployment": "agentbus-" + alias,
            "model": model,
            "version": version,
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
        case="padding",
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
        request_limit=8,
        wire_bytes=44_000,
        framing_tokens=4_000,
        generation_tokens=4096,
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


def scripted_plan():
    path = "tests/test_padding.py"
    step = AzurePlanStepWire(
        id="step-1",
        title="Add encoding coverage",
        description=TASK,
        risk="low",
        execution_kind="implementation",
        assigned_role="coder",
        maximum_attempts=1,
        expected_outputs=[path],
        dependencies=[],
        done_criteria=["Targeted and full pytest pass."],
        required_capabilities=["filesystem.create", "filesystem.write"],
        targeted_files=[path],
        targeted_symbols=None,
        proposed_tests=[path],
        expected_impacted_components=None,
        architecture_constraints=None,
    )
    plan = AzurePlannerOutputWire(
        goal=TASK,
        steps=[step],
        test_strategy="pytest",
        done_criteria=["Tests pass."],
        targeted_files=[path],
        targeted_symbols=None,
        proposed_tests=[path],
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

    writes = iter(
        [
            {
                "action": "tool_call",
                "tool_call": {
                    "tool_name": "filesystem.write",
                    "arguments_json": json.dumps(
                        {"path": "tests/test_padding.py", "content": PADDING}
                    ),
                    "expected_capabilities": ["filesystem.write", "filesystem.create"],
                    "timeout_seconds": None,
                    "invocation_revision": 1,
                    "idempotency_key": "padding-coverage",
                },
                "summary": None,
            },
            {"action": "finish", "tool_call": None, "summary": "Added encoding tests."},
        ]
    )

    def send(request):
        number, role = request.extensions["syndra_reservation"]
        route = budget.routes[role]
        if role == "planner":
            data = scripted_plan()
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
                "model": f"{route.model}-{route.version}",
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


def run(target, private, *, wheel=None):
    import httpx
    import openai

    target.mkdir(parents=True, exist_ok=False)
    private.mkdir(parents=True, mode=0o700, exist_ok=False)
    draft = proposal()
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
        source = manager.clone(benchmark("padding"))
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
                    execute(target, ledger, private, facts)
            finally:
                capture(private, target, facts)
        facts.update(ledger.summary())
        ledger.verify(facts)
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
    args = parser.parse_args()
    print(json.dumps(run(args.output.resolve(), args.private.resolve())))
