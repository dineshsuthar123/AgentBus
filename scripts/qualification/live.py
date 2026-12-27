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
from agentbus.evaluation.suites import (
    CALCULATOR_CASE,
    CALCULATOR_LIMITS,
    CALCULATOR_OUTPUT,
    CALCULATOR_WIRE_BYTES,
)
from agentbus.models import azure_openai
from agentbus.models.types import ModelRole

from .azure_budget import MANIFEST, PIN, Ledger, digest, persist, reviewed
from .azure_campaign import CAMPAIGN_PIN, CLAIMS, CONSENT, claim, finish
from .evidence import evaluation, require
from .live_capture import capture, files

REQUIRED = (
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_DEFAULT_DEPLOYMENT",
    MANIFEST,
    PIN,
    CAMPAIGN_PIN,
    CLAIMS,
    CONSENT,
)


def missing():
    return [name for name in REQUIRED if not os.environ.get(name)]


def check_fit(budget):
    from agentbus.evaluation.budget import EvaluationBudget

    if budget.case == CALCULATOR_CASE:
        require(
            budget.logical_tokens == CALCULATOR_LIMITS["max_tokens"]
            and budget.request_limit == CALCULATOR_LIMITS["max_requests"]
            and budget.wire_bytes >= CALCULATOR_WIRE_BYTES
            and budget.generation_tokens
            >= max(CALCULATOR_OUTPUT, EvaluationBudget.DEFAULT_OUTPUT_RESERVATION)
            and budget.request_limit * (budget.input_tokens + budget.generation_tokens)
            <= budget.logical_tokens,
            "Calculator requires the sized transport and logical token envelope",
        )
    elif budget.case == "padding":
        require(
            budget.request_limit >= 5
            and budget.wire_bytes >= 20 * 1024
            and budget.generation_tokens >= 2048,
            "Insufficient headroom for the scripted padding rehearsal",
        )

    else:
        from .live_cases import contract

        spec = contract(budget.case)
        require(
            all(
                getattr(budget, key) == spec[key]
                for key in (
                    "request_limit",
                    "wire_bytes",
                    "framing_tokens",
                    "generation_tokens",
                    "logical_tokens",
                )
            ),
            "Unreviewed case envelope",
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

    check_fit(ledger.budget)
    runner = EvaluationRunner(
        results_dir=private / "runs", owned_fixture_root=private / "fixtures"
    )
    run = runner.run(
        "release-azure-smoke",
        variant_id="durable-azure",
        live=True,
        preserve_fixtures=True,
        max_requests=ledger.budget.request_limit,
        max_tokens=ledger.budget.logical_tokens,
        timeout_seconds=CALCULATOR_LIMITS["max_elapsed_seconds"],
    )
    from .corpus import command

    (root,) = (private / "fixtures").glob("*/*/repo")
    changes = command(root, "git", "diff", "--name-only", "HEAD").splitlines()
    patch_bytes = command(
        root, "git", "diff", "--no-ext-diff", "--binary", "HEAD"
    ).encode()
    with (private / "candidate.diff").open("xb") as fp:
        fp.write(patch_bytes)
    (result,) = run.case_results
    facts.update(
        diff_sha256=digest(patch_bytes),
        outcome=result.run_status,
        verifier=result.verifier_passed,
        reviewer=result.reviewer_approved,
    )
    require(
        changes == ["calculator.py", "test_calculator.py"]
        and patch_bytes
        and not command(root, "git", "ls-files", "--others", "--exclude-standard"),
        "Unexpected calculator effects",
    )
    usage = run.aggregate_metrics.provider
    facts.update(reported_tokens=usage.total_tokens)
    require(
        ledger.requests
        and ledger.requests == usage.requests
        and 0 < usage.total_tokens <= ledger.budget.logical_tokens
        and usage.fallbacks == 0
        and not run.variant.fallback_enabled,
        "Missing Azure usage, unexpected fallback or token overrun",
    )
    facts.update(evaluation(run.model_dump(), azure=True))
    # Check behavior independently of the model-written tests in the private fixture.
    command(
        root,
        sys.executable,
        "-I",
        "-B",
        "-c",
        "from runpy import run_path; c=run_path('calculator.py'); "
        "assert all(c['subtract'](a,b)==a-b and c['add'](a,b)==a+b "
        "for a in (-8,0,7) for b in (-3,0,5))",
    )
    facts["quality"] = "PASS"


def smoke(target, *, case, directory, source):
    from .padding import execute, wheel_origin

    budget = reviewed(case)
    check_fit(budget)
    require(
        budget.source_sha == source and wheel_origin(directory) == budget.wheel_sha256,
        "Unreviewed source or wheel",
    )
    import importlib.metadata

    from .corpus import command
    from .live_cases import contract

    harness = Path(__file__).resolve().parents[2]
    require(
        command(harness, "git", "rev-parse", "HEAD").strip() == source
        and not command(harness, "git", "status", "--porcelain"),
        "Qualification harness differs from delivered revision",
    )
    if case in (CALCULATOR_CASE, "padding", "reject"):
        for package in contract(case)["recipe"]:
            name, version = package.split("==")
            require(
                importlib.metadata.version(name) == version,
                "Unreviewed Python dependency",
            )
    else:
        from .upstream import LOCK, NODE

        lock = Path(os.environ["SYNDRA_AZURE_JS_LOCK"])
        require(
            "pytest==" + importlib.metadata.version("pytest")
            == contract(case)["recipe"][0]
            and lock.is_absolute()
            and digest(lock.read_bytes()) == LOCK
            and command(harness, "node", "--version").strip() == NODE,
            "Use reviewed JavaScript runtime and lock",
        )
    config = configuration(budget)
    target = target.resolve()
    private = Path(os.environ[MANIFEST]).resolve().parent / (
        "attempt-" + budget.approval_id
    )
    require(not private.is_relative_to(target.parent), "Use separate private custody")
    ledger = Ledger(target, config.azure_openai_endpoint, budget)
    require(not target.exists() and not private.exists(), "Attempt path already used")
    receipt = claim(budget)
    target.mkdir(parents=True, exist_ok=False)
    # The operator grants exactly one attempt per approval ID in a private,
    # persistent directory on one bound machine, even with a new output path.
    private.mkdir(mode=0o700, exist_ok=False)
    facts = {
        **receipt,
        "case": case,
        "quality": "NOT_RUN",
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
        "SYNDRA_AZURE_JS_LOCK",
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
                    elif case == CALCULATOR_CASE:
                        calculator(private, ledger, facts)
                    else:
                        from .live_cases import execute as execute_external

                        execute_external(target, ledger, private, facts)
            finally:
                try:
                    capture(private, target, facts, private_source=True)
                except BaseException as exc:
                    facts["capture_error"] = type(exc).__name__
                    raise
        facts.update(ledger.summary())
        ledger.verify(facts)
        require(
            facts["trace"] == "PASS" and facts["replay"] == "PASS",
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
            finish(budget, facts, target)


def main():
    from .live_cases import CASES

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--authorize-azure", action="store_true")
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--case", choices=CASES, required=True)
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
