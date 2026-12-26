"""One installed, isolated Azure evaluation with a reviewed transport budget."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from agentbus.config import AgentBusConfig
from agentbus.models import azure_openai
from agentbus.models.types import ModelRole

from .azure_budget import MANIFEST, PIN, Ledger, persist, reviewed
from .evidence import evaluation, require
from .live_capture import capture, files

REQUIRED = (
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_DEFAULT_DEPLOYMENT",
    MANIFEST,
    PIN,
)


def missing():
    return [name for name in REQUIRED if not os.environ.get(name)]


def check_fit(budget):
    # At least planner, implementer, task reviewer and final reviewer, even if
    # the coder could finish in a single call. Preserve the old token limit.
    from agentbus.evaluation.budget import EvaluationBudget

    if budget.case == "release-azure-calculator":
        if 4 * EvaluationBudget.DEFAULT_OUTPUT_RESERVATION > 2000:
            raise ValueError("Calculator requires a separately reviewed token budget")
    else:
        require(
            budget.request_limit >= 5
            and budget.wire_bytes >= 18876
            and budget.generation_tokens >= 2048,
            "Insufficient headroom for the scripted padding rehearsal",
        )


def configuration(budget):
    config = AgentBusConfig(
        provider_name="azure",
        enable_provider_fallback=False,
        azure_openai_api_key=os.environ["AZURE_OPENAI_API_KEY"],
        azure_openai_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
        azure_openai_api_mode=os.getenv("AZURE_OPENAI_API_MODE", "responses"),
        azure_openai_max_retries=0,
        model_max_retries=0,
        **{
            f"azure_openai_{role.value}_deployment": os.getenv(
                f"AZURE_OPENAI_{role.value.upper()}_DEPLOYMENT"
            )
            for role in ModelRole
        },
    )
    require(
        config.azure_openai_api_mode == budget.api_mode, "Unreviewed Azure API mode"
    )
    for role in ModelRole:
        require(
            config.validate_provider_configuration("azure", role=role.value)
            == budget.routes[role.value].deployment,
            "Unreviewed Azure deployment",
        )
    return config


@contextlib.contextmanager
def bounded_transport(ledger, config):
    """Run in the dedicated qualification process only. Each SDK send is metered."""
    import httpx
    import openai

    factory = openai.OpenAI
    provider = azure_openai.AzureOpenAIProvider
    with contextlib.ExitStack() as stack:

        def bounded_provider(**kwargs):
            role = kwargs["role"].value

            def client(**options):
                require(options["max_retries"] == 0, "SDK retries are forbidden")
                transport = stack.enter_context(
                    httpx.Client(
                        transport=httpx.HTTPTransport(retries=0, trust_env=False),
                        trust_env=False,
                        follow_redirects=False,
                        event_hooks={
                            "request": [lambda request: ledger.reserve(request, role)],
                            "response": [ledger.record],
                        },
                    )
                )
                return factory(http_client=transport, **options)

            return provider(
                **kwargs,
                max_output_tokens=ledger.budget.generation_tokens,
                client_factory=client,
            )

        with (
            patch.object(azure_openai, "AzureOpenAIProvider", bounded_provider),
            patch.object(openai, "OpenAI", side_effect=ValueError("Unmetered client")),
            patch.object(AgentBusConfig, "from_env", return_value=config),
        ):
            yield


def calculator(private, ledger, facts):
    from agentbus.evaluation.runner import EvaluationRunner

    runner = EvaluationRunner(
        results_dir=private / "runs", owned_fixture_root=private / "fixtures"
    )
    run = runner.run(
        "release-azure-smoke",
        variant_id="durable-azure",
        live=True,
        preserve_fixtures=True,
        max_requests=ledger.budget.request_limit,
        max_tokens=2000,
        timeout_seconds=180,
    )
    usage = run.aggregate_metrics.provider
    facts.update(reported_tokens=usage.total_tokens)
    require(
        ledger.requests
        and usage.requests
        and 0 < usage.total_tokens <= 2000
        and usage.fallbacks == 0
        and not run.variant.fallback_enabled,
        "Missing Azure usage, unexpected fallback or token overrun",
    )
    facts.update(evaluation(run.model_dump(), azure=True))


def smoke(target, *, case, directory, source):
    from .padding import execute, wheel_origin

    budget = reviewed(case)
    check_fit(budget)
    require(
        budget.source_sha == source and wheel_origin(directory) == budget.wheel_sha256,
        "Unreviewed source or wheel",
    )
    config = configuration(budget)
    target = target.resolve()
    private = Path(os.environ[MANIFEST]).resolve().parent / (
        "attempt-" + budget.approval_id
    )
    require(not private.is_relative_to(target.parent), "Use separate private custody")
    ledger = Ledger(target, config.azure_openai_endpoint, budget)
    target.mkdir(parents=True, exist_ok=False)
    # The operator grants exactly one attempt per approval ID in a private,
    # persistent directory on one bound machine, even with a new output path.
    private.mkdir(mode=0o700, exist_ok=False)
    facts = {
        "status": "FAIL",
        "provider": "azure",
        "deployment": config.azure_openai_default_deployment,
        "attempts": 1,
        "wheel_sha256": budget.wheel_sha256,
        "source_sha": source,
        "budget_sha256": os.environ[PIN],
        "trace": "NOT_RUN",
        "replay": "NOT_RUN",
    }
    persist(private / "started.json", facts)
    env = {"SYNDRA_PROVIDER": "azure", "SYNDRA_ENABLE_PROVIDER_FALLBACK": "false"}
    for key in (
        "SystemRoot",
        "SYSTEMROOT",
        "PATH",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "COMSPEC",
        "PATHEXT",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        with (
            patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            try:
                with bounded_transport(ledger, config):
                    if case == "padding":
                        execute(target, ledger, private, facts)
                    else:
                        calculator(private, ledger, facts)
            finally:
                try:
                    capture(private, target, facts)
                except BaseException as exc:
                    facts["capture_error"] = type(exc).__name__
                    raise
        facts.update(ledger.summary())
        ledger.verify(facts)
        require(
            facts["trace"] == "PASS" and facts["replay"] in {"PASS", "INCOMPATIBLE"},
            "Trace or offline replay failed",
        )
        for row in facts.get("cases", []):
            row.update(trace=facts["trace"], replay=facts["replay"])
        facts["status"] = "PASS"
        return facts
    except BaseException as exc:
        facts["failure"] = type(exc).__name__
        raise
    finally:
        try:
            facts.update(ledger.summary())
        finally:
            persist(target / "outcome.json", facts)
            persist(target / "inventory.json", files(target))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--authorize-azure", action="store_true")
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument(
        "--case", choices=["padding", "release-azure-calculator"], required=True
    )
    args = parser.parse_args()
    if not args.authorize_azure or missing() or not sys.flags.isolated:
        parser.error(
            "Requires an isolated wheel, --authorize-azure and reviewed budget inputs. Missing "
            + ", ".join(missing())
        )
    try:
        print(
            json.dumps(
                smoke(
                    args.output, case=args.case, directory=args.dist, source=args.source
                )
            )
        )
    except Exception as exc:  # noqa: BLE001 - never expose provider internals or credentials
        raise SystemExit(
            "Azure evaluation failed. Check the private attempt and reservation ledger. "
            + type(exc).__name__
        ) from None


if __name__ == "__main__":
    main()
