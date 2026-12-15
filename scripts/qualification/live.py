"""One paid smoke, only for an explicitly budgeted, isolated Azure deployment."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from agentbus.models.azure_openai import normalize_azure_v1_endpoint

from .evidence import evaluation, require

REQUIRED = (
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_DEFAULT_DEPLOYMENT",
)
CONFIRM = "SYNDRA_AZURE_APPROVED_16000_CONTEXT_20_USD_PER_MILLION"
MAX_CALLS = 8


def missing():
    names = [name for name in REQUIRED if not os.environ.get(name)]
    if os.environ.get(CONFIRM) != "yes":
        names.append(CONFIRM)
    return names


class Ledger:
    """Persist a conservative reservation before dispatch. Never refund a lost response."""

    def __init__(self, path, endpoint, model):
        self.path = path
        self.expected = normalize_azure_v1_endpoint(endpoint)
        require(
            urlsplit(self.expected).hostname.endswith(
                (".openai.azure.com", ".services.ai.azure.com")
            ),
            "Use a dedicated Azure resource",
        )
        self.model = model
        self.lock = threading.Lock()
        self.requests = 0

    def reserve(self, request):
        with self.lock:
            require(self.requests < MAX_CALLS, "Request cap")
            require(
                request.method == "POST"
                and str(request.url)
                in {self.expected + "responses", self.expected + "chat/completions"},
                "Unexpected Azure destination",
            )
            require(
                json.loads(request.content)["model"] == self.model,
                "Unexpected deployment",
            )
            self.requests += 1
            with (self.path / f"request-{self.requests}.json").open(
                "x", encoding="utf-8"
            ) as file:
                json.dump(self.summary(), file)
                file.flush()
                os.fsync(file.fileno())

    def summary(self):
        return {
            "requests": self.requests,
            "reserved_usd": round(self.requests * 0.32, 2),
            "reserved_tokens": self.requests * 16000,
        }


def smoke(target, *, itsdangerous=None):
    import httpx
    import openai

    from agentbus.evaluation.runner import EvaluationRunner

    target.mkdir(parents=True, exist_ok=False)
    env = {key: os.environ[key] for key in REQUIRED}
    deployment = env["AZURE_OPENAI_DEFAULT_DEPLOYMENT"]
    ledger = Ledger(target, env["AZURE_OPENAI_ENDPOINT"], deployment)
    factory = openai.OpenAI

    def bounded_client(**kwargs):
        require(kwargs["max_retries"] == 0, "SDK retries are forbidden")
        transport = httpx.Client(
            event_hooks={"request": [ledger.reserve]},
            trust_env=False,
            follow_redirects=False,
        )
        return factory(http_client=transport, **kwargs)

    from agentbus.config import AgentBusConfig

    config = AgentBusConfig(
        provider_name="azure",
        enable_provider_fallback=False,
        azure_openai_api_key=env["AZURE_OPENAI_API_KEY"],
        azure_openai_endpoint=env["AZURE_OPENAI_ENDPOINT"],
        azure_openai_default_deployment=deployment,
        azure_openai_max_retries=0,
    )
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
    with tempfile.TemporaryDirectory(prefix="syndra-live-") as directory:
        root = Path(directory)
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(openai, "OpenAI", bounded_client),
            patch.object(AgentBusConfig, "from_env", return_value=config),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            if itsdangerous:
                from .padding import execute

                return execute(target, ledger, deployment, itsdangerous)
            runner = EvaluationRunner(
                results_dir=root / "runs", owned_fixture_root=root / "fixtures"
            )
            run = runner.run(
                "release-azure-smoke",
                variant_id="durable-azure",
                live=True,
                max_requests=MAX_CALLS,
                max_tokens=2000,
                timeout_seconds=180,
            )
        usage = run.aggregate_metrics.provider
        require(
            ledger.requests
            and usage.requests
            and 0 < usage.total_tokens <= 2000
            and usage.fallbacks == 0
            and not run.variant.fallback_enabled,
            "Missing Azure usage, unexpected fallback or token overrun",
        )
        return {
            "status": "PASS",
            "provider": "azure",
            "deployment": deployment,
            "reported_tokens": usage.total_tokens,
            **ledger.summary(),
            **evaluation(run.model_dump(), azure=True),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--authorize-azure", action="store_true")
    parser.add_argument(
        "--itsdangerous", type=Path, help="Installed candidate distribution directory"
    )
    args = parser.parse_args()
    if not args.authorize_azure or missing():
        parser.error(
            "Requires --authorize-azure and all reviewed budget inputs. Missing "
            + ", ".join(missing())
        )
    try:
        print(json.dumps(smoke(args.output, itsdangerous=args.itsdangerous)))
    except Exception as exc:  # noqa: BLE001 - never expose provider internals or credentials
        # Never log provider bodies or credentials.
        raise SystemExit(
            "Azure smoke failed. Check the reservation ledger. " + type(exc).__name__
        ) from None


if __name__ == "__main__":
    main()
