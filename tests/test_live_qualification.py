"""Offline verification of the single-use live evaluation path. No Azure SDK required."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from agentbus.config import AgentBusConfig
from agentbus.execution.models import RunRecord
from agentbus.execution.state_store import StateStore
from agentbus.models.azure_openai import AzureOpenAIProvider
from agentbus.models.errors import ModelOutputError
from agentbus.trace import RuntimeTrace, TraceSpanType, TraceStatus
from agentbus.trace.sealing import seal_run_provenance
from scripts.qualification.azure_budget import (
    MANIFEST,
    PIN,
    Budget,
    Ledger,
    digest,
    encode,
    reconcile,
    reviewed,
)
from scripts.qualification.azure_preflight import ENDPOINT, proposal
from scripts.qualification.live import check_fit, configuration
from scripts.qualification.live_capture import capture


def active(**changes):
    return proposal().model_copy(
        update={
            "expires": datetime.now(UTC) + timedelta(minutes=30),
            "approval_id": "operator-test",
            "source_sha": "a" * 40,
            "wheel_sha256": "b" * 64,
            **changes,
        }
    )


def test_budget_requires_fresh_pinned_price_and_deployment_proof(tmp_path, monkeypatch):
    budget = active()
    deploy = encode(
        {
            "version_upgrade_option": "NoAutoUpgrade",
            "observed_at": datetime.now(UTC).isoformat(),
            "endpoint_sha256": budget.endpoint_sha256,
            "routes": budget.model_dump(mode="json")["routes"],
        }
    )
    sheet = encode({"sku": "test-fixture"})
    terms = encode(
        {
            "valid_until": budget.expires.isoformat(),
            "deployment_record_sha256": digest(deploy),
            "billing": "text-token-only-no-additional-charges",
            "input_bound": "utf8-wire-bytes-plus-framing",
            "framing_tokens": budget.framing_tokens,
            "rates_nano_usd": budget.rates_nano_usd.model_dump(),
            "price_sheet_sha256": digest(sheet),
        }
    )
    raw = (
        active(
            expires=budget.expires,
            deployment_record_sha256=digest(deploy),
            text_only_contract_sha256=digest(terms),
        )
        .model_dump_json()
        .encode()
    )
    path = tmp_path / "cost.json"
    path.write_bytes(raw)
    (tmp_path / "deployment_record.json").write_bytes(deploy)
    (tmp_path / "text_only_contract.json").write_bytes(terms)
    (tmp_path / "price_sheet.json").write_bytes(sheet)
    monkeypatch.setenv(MANIFEST, str(path))
    monkeypatch.setenv(PIN, "d" * 64)
    with pytest.raises(ValueError, match="Unreviewed"):
        reviewed("padding")
    monkeypatch.setenv(PIN, digest(raw))
    assert reviewed("padding").nano_usd == 273_920_000
    with pytest.raises(ValueError, match="expired"):
        reviewed("release-azure-calculator")
    (tmp_path / "price_sheet.json").write_bytes(b"changed")
    with pytest.raises(ValueError, match="pricing"):
        reviewed("padding")


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_limit", 9),
        ("request_limit", True),
        ("generation_tokens", 0),
        ("wire_bytes", 80000),
        ("authorized_nano_usd", 2_560_000_001),
        ("api_mode", "chat_completions"),
        ("routes", {}),
        (
            "rates_nano_usd",
            {"input": 4000, "output": 20000, "cached_input": 4000, "reasoning": 100000},
        ),
    ],
)
def test_budget_rejects_unbounded_or_unsupported_inputs(field, value):
    fields = proposal().model_dump(mode="json")
    with pytest.raises(ValueError):
        Budget.model_validate_json(encode({**fields, field: value}))


def test_preflight_rejects_old_smoke_estimate_and_wrong_role(monkeypatch):
    budget = active()
    check_fit(budget)
    with pytest.raises(ValueError, match="headroom"):
        check_fit(active(request_limit=3))
    with pytest.raises(ValueError, match="Calculator"):
        check_fit(active(case="release-azure-calculator"))
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("AZURE_OPENAI_API_MODE", "responses")
    for role, route in budget.routes.items():
        monkeypatch.setenv(f"AZURE_OPENAI_{role.upper()}_DEPLOYMENT", route.deployment)
    assert not configuration(budget).enable_provider_fallback
    monkeypatch.setenv("AZURE_OPENAI_CODER_DEPLOYMENT", "wrong-deployment")
    with pytest.raises(ValueError, match="deployment"):
        configuration(budget)


def test_parallel_senders_lost_reply_and_crashed_writer_never_refund_slots(tmp_path):
    budget = active()
    (tmp_path / "request-1.json").write_bytes(b"{")

    def send(_):
        # Distinct ledgers have no common in-memory mutex.
        ledger = Ledger(tmp_path, ENDPOINT, budget)
        req = httpx.Request(
            "POST",
            ENDPOINT + "responses",
            json={
                "model": "agentbus-coder",
                "store": False,
                "input": "test",
                "max_output_tokens": budget.generation_tokens,
            },
        )
        try:
            ledger.reserve(req, "coder")
        except ValueError as exc:
            assert str(exc) == "Request cap"
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(send, range(48))) == 7
    assert Ledger(tmp_path, ENDPOINT, budget).summary()["unreconciled"] == 8


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
def test_actual_generation_cap_and_partial_json_never_accepted(mode):
    calls = []

    def respond(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            status="incomplete",
            output_text='{"approved":true}',
            choices=[
                SimpleNamespace(
                    finish_reason="length",
                    message=SimpleNamespace(content='{"approved":true}'),
                )
            ],
        )

    method = SimpleNamespace(create=respond)
    client = SimpleNamespace(responses=method, chat=SimpleNamespace(completions=method))
    provider = AzureOpenAIProvider(
        endpoint=ENDPOINT,
        deployment="test",
        api_key="fake",
        max_output_tokens=123,
        api_mode=mode,
        client=client,
    )
    with pytest.raises(ModelOutputError, match="incomplete"):
        provider.generate_json("judge", system_prompt="Review the task")
    expected = "max_output_tokens" if mode == "responses" else "max_completion_tokens"
    assert len(calls) == 1 and calls[0][expected] == 123


def test_reconcile_rejects_model_drift_bad_totals_and_excess_reasoning():
    budget = active()
    usage = {"input_tokens": 30, "output_tokens": 4, "total_tokens": 34}
    data = {"model": "gpt-5.3-codex-2026-02-24", "status": "incomplete", "usage": usage}
    assert not reconcile(budget, 1, "coder", data)["completed"]
    for invalid in (
        {"model": "another-model"},
        {"usage": {**usage, "total_tokens": 33}},
        {"usage": {**usage, "output_tokens_details": {"reasoning_tokens": 5}}},
        {"usage": {**usage, "output_tokens": 4097, "total_tokens": 4127}},
    ):
        with pytest.raises(ValueError):
            reconcile(budget, 1, "coder", {**data, **invalid})


@pytest.mark.parametrize("terminal", [True, False])
def test_export_before_cleanup_or_keep_unfinalized_diagnostics(tmp_path, terminal):
    owner = tmp_path / "fixtures" / "suite" / "case"
    root = owner / "repo"
    root.mkdir(parents=True)
    config = AgentBusConfig(
        workspace_dir=str(root), state_db=str(owner / "runtime-state.db")
    )
    store = StateStore(config.state_database_path)
    store.create_run(
        RunRecord(
            run_id="test-run",
            original_task="confidential prompt",
            model="fake",
            workspace=str(root),
            graph_data={"version": 1, "tasks": []},
        )
    )
    runtime = RuntimeTrace.open(
        store, "test-run", object_root=config.trace_store_path, workspace=root
    )
    with runtime.scope(runtime.root_context):
        runtime.call(
            TraceSpanType.VERIFIER,
            "test verifier",
            lambda: {"passed": True, "exit_code": 0},
            capture="json",
        )
    out = tmp_path / "report"
    out.mkdir()
    facts = {}
    if terminal:
        trace = runtime.finish(status=TraceStatus.SUCCEEDED)
        seal_run_provenance(
            trace,
            state_store=store,
            object_store=runtime.object_store,
            configuration={"provider": "fake"},
            task_graph={"version": 1, "tasks": []},
            final_repository_tree_sha256="c" * 64,
        )
        capture(tmp_path, out, facts)
        assert facts["trace"] == facts["replay"] == "PASS"
        receipt = json.loads((out / "replay.json").read_bytes())
        assert receipt["network_calls"] == receipt["provider_calls"] == 0
    else:
        with pytest.raises(ValueError, match="Unfinalized"):
            capture(tmp_path, out, facts)
        assert facts["trace"] == "INTERRUPTED"
    assert config.state_database_path.exists()
    assert (out / "invocations.json").is_file()
    assert b"confidential prompt" not in b"".join(p.read_bytes() for p in out.iterdir())


def test_calculator_measured_transport_envelope_is_required():
    from agentbus.evaluation.suites import CALCULATOR_CASE, release_azure_smoke_suite

    draft = proposal(CALCULATOR_CASE)
    check_fit(draft)
    (case,) = release_azure_smoke_suite().cases
    assert case.metadata["limits"]["max_tokens"] == draft.logical_tokens
    assert draft.request_limit == 6
    for changes in (
        {"logical_tokens": 2000},
        {"request_limit": 5},
        {"generation_tokens": 2047},
        {"wire_bytes": 18976},
        {"framing_tokens": draft.framing_tokens + 1},
    ):
        with pytest.raises(ValueError, match="Calculator"):
            check_fit(draft.model_copy(update=changes))


def test_exact_exported_wire_id_can_differ_from_version_suffix():
    budget = active()
    route = budget.routes["coder"]
    budget.routes["coder"] = route.model_copy(
        update={"response_model": "exact-exported-id"}
    )
    data = {
        "model": "exact-exported-id",
        "status": "completed",
        "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
    }
    assert reconcile(budget, 1, "coder", data)["completed"]
    with pytest.raises(ValueError, match="Returned model"):
        reconcile(budget, 1, "coder", {**data, "model": route.response_model})


def test_replay_requires_recorded_provider_pairs_and_exact_decisions():
    from agentbus.replay.substitutions import MODEL_ENVELOPE_MEDIA_TYPE
    from agentbus.trace.models import ReplayMode
    from scripts.qualification.live_capture import validate_playback

    envelope = SimpleNamespace(replayable=True, media_type=MODEL_ENVELOPE_MEDIA_TYPE)
    request = SimpleNamespace(span_id="req", span_type=TraceSpanType.PROVIDER_REQUEST)
    response = SimpleNamespace(
        span_id="res",
        parent_span_id="req",
        span_type=TraceSpanType.PROVIDER_RESPONSE,
        output_references=[envelope],
    )
    trace = SimpleNamespace(
        run_id="run", trace_id="trace", status="succeeded", spans=[request, response]
    )
    session = SimpleNamespace(
        source_run_id="run",
        source_trace_id="trace",
        mode=ReplayMode.OFFLINE,
        missing_inputs=[],
        changed_input_names=[],
        fork=False,
        policy_drift=[],
        intelligence_drift=[],
        failure_category=None,
        substitutions=["req", "res"],
        span_results=[
            SimpleNamespace(
                span_id=x,
                succeeded=True,
                drift=[],
                process_dispatched=False,
                action=SimpleNamespace(value="substituted"),
            )
            for x in ("req", "res")
        ],
    )
    result = SimpleNamespace(
        session=session,
        source_status="succeeded",
        replayed_status="succeeded",
        verifier_result={"passed": True},
        reviewer_result={"approved": False},
    )
    facts = {"verifier": True, "reviewer": False}
    validate_playback(result, trace, facts)
    for obj, key, value in (
        (session, "missing_inputs", ["missing"]),
        (session, "substitutions", ["req"]),
        (response, "parent_span_id", "other"),
        (envelope, "replayable", False),
        (result, "reviewer_result", {"approved": True}),
        (session, "span_results", session.span_results[::-1]),
    ):
        original = getattr(obj, key)
        setattr(obj, key, value)
        with pytest.raises(ValueError):
            validate_playback(result, trace, facts)
        setattr(obj, key, original)


def test_offline_padding_examples_survive_private_trace_serialization():
    from agentbus.trace.redaction import canonical_json_bytes, contains_secret_material
    from scripts.qualification.azure_preflight import PADDING_TESTS

    assert not contains_secret_material(canonical_json_bytes(PADDING_TESTS))
    assert contains_secret_material(canonical_json_bytes("person@example.org"))
    with pytest.raises(ValueError, match="headroom"):
        check_fit(active(wire_bytes=18876))
