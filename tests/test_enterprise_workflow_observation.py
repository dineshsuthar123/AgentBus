"""Exercise the actual mixed-load journey and driver without dispatch services."""

import asyncio
import json
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from scripts import enterprise_mixed_load as load
from scripts.enterprise_ha_load_summary import account
from scripts.enterprise_workflow_evidence import WorkflowJournal, private_directory

TENANT = load.Tenant("benchmark-alpha", "private-owner", "a" * 32, "private-bearer", 7)
EXPECTED = load.digest({"fixture": TENANT.id, "approved": True})


def reply(status):
    return {
        "id": "b" * 32, "definition_id": "load-digest", "revision": TENANT.revision,
        "requester_id": "agent." + TENANT.agent, "status": status,
        "steps": [{
            "id": "c" * 32, "workflow_step": "digest", "kind": "digest.verify.v1", "status": status,
            "result": {"match": True, "observed_sha256": EXPECTED, "expected_sha256": EXPECTED}
            if status == "succeeded" else None,
        }],
    }


def observe(monkeypatch, last, at, expected):
    calls = []
    pause = AsyncMock()
    monkeypatch.setattr(load.asyncio, "sleep", pause)

    def respond(request):
        calls.append(request.method)
        route = load.RUNTIME + "/workflow-runs"
        assert request.url.path == (route if len(calls) == 1 else route + "/" + "b" * 32)
        return httpx.Response(202 if len(calls) == 1 else 200,
                              json=last if len(calls) == at + 1 else reply("running"))

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=load.ORIGIN) as client:
            attempt = load.Attempt()
            try:
                await load.journey(client, TENANT, "workflow_execute", 0, attempt)
            except load.Classification as exc:
                assert str(exc) == expected
            else:
                assert expected == "ok"
            assert attempt.admitted and not attempt.write_unresolved
            assert attempt.workflow.polls == at

    asyncio.run(check())
    assert calls == ["POST"] + ["GET"] * at
    assert [call.args for call in pause.await_args_list] == [(0.5,)] * at


@pytest.mark.parametrize("at", [0, 19, 20])
def test_first_verified_success_including_final_permitted_response(monkeypatch, at):
    observe(monkeypatch, reply("succeeded"), at, "ok")


@pytest.mark.parametrize(("state", "expected"), [
    ("running", "workflow_not_observed"),
    ("failed", "workflow_failed"),
    ("cancelled", "workflow_cancelled"),
    ("uncertain", "workflow_uncertain"),
])
def test_final_status_is_never_retried(monkeypatch, state, expected):
    observe(monkeypatch, reply(state), 20, expected)


@pytest.mark.parametrize("result", [
    None, [], {}, {"match": True}, {"match": "true", "observed_sha256": EXPECTED, "expected_sha256": EXPECTED},
    {"match": 1, "observed_sha256": EXPECTED, "expected_sha256": EXPECTED},
    {"match": True, "observed_sha256": "invalid", "expected_sha256": EXPECTED},
])
def test_malformed_success_is_not_evidence(monkeypatch, result):
    last = reply("succeeded")
    last["steps"][0]["result"] = result
    observe(monkeypatch, last, 20, "workflow_invalid_evidence")


@pytest.mark.parametrize("change", [{"match": False}, {"observed_sha256": "d"*64}, {"expected_sha256": "d"*64}])
def test_digest_must_match_the_fixture(monkeypatch, change):
    last = reply("succeeded")
    last["steps"][0]["result"].update(change)
    observe(monkeypatch, last, 1, "workflow_result_mismatch")


@pytest.mark.parametrize("change", [{"id": "d"*32}, {"requester_id": "someone"}, {"revision": 6},
                                     {"definition_id": "other"}])
def test_never_accept_another_run(monkeypatch, change):
    observe(monkeypatch, {**reply("succeeded"), **change}, 1, "workflow_identity_mismatch")


def test_reject_other_job_and_missing_steps(monkeypatch):
    last = reply("succeeded")
    last["steps"][0]["id"] = "e" * 32
    observe(monkeypatch, last, 1, "workflow_identity_mismatch")
    observe(monkeypatch, {**last, "steps": []}, 0, "workflow_invalid_evidence")


@pytest.mark.parametrize(("failure", "expected", "ms"), [
    (None, "ok", 4630), (None, "ok", 4631),
    (TimeoutError, "journey_timeout", 25000), (httpx.ReadError, "transport_ReadError", 500),
    (asyncio.CancelledError, "workflow_interrupted", 500), (RuntimeError, "workflow_interrupted", 500),
])
def test_private_journal_survives_failures(monkeypatch, tmp_path, failure, expected, ms):
    # Keep a slow client constructor from consuming the one-second offer window.
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(load, "time", clock)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(load, "setup", lambda *_: TENANT)
    monkeypatch.setattr(load, "connection_resources", lambda _: {})
    monkeypatch.setattr(load, "telemetry_entries", lambda _: {})
    monkeypatch.setattr(load, "METRICS_DSN", None)
    monkeypatch.setenv("SYNDRA_QUALIFICATION_DIAGNOSTICS", "1")
    sent = []

    async def submit(client, url, *, headers, json):
        sent.append(json["idempotency_key"])
        return httpx.Response(202, json={**reply("running"), "extra": "private-body"})

    async def get(client, url, *, headers):
        clock.monotonic.return_value += ms / 1000
        if failure:
            raise failure("private-exception")
        return httpx.Response(200, json=reply("succeeded"))

    monkeypatch.setattr(httpx.AsyncClient, "post", submit)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    output = tmp_path / "public" / "trial.json"
    output.parent.mkdir()
    with WorkflowJournal(output, "project", "db", "harness", "application", "image") as journal:
        run = load.run(1, 1, 0, None, output.with_suffix(".progress.json"), profile="workflow",
                       arrival_rate=1, target_deadline_ms=4630, journal=journal)
        if failure in (asyncio.CancelledError, RuntimeError):
            if failure is RuntimeError:
                with pytest.raises(ExceptionGroup):
                    asyncio.run(run)
            else:
                # TaskGroup suppresses a child cancellation. Lost offers must prevent a complete report.
                with pytest.raises(RuntimeError, match="lost a terminal outcome"):
                    asyncio.run(run)
        else:
            report = asyncio.run(run)
            counts = account(report["outcomes"], report["journey_accounting"], "workflow")
            assert counts["offered"] == 1 and counts["unresolved_effect"] == 0
            assert counts["other_failure"] == int(bool(failure))
            assert counts["late_correct"] == int(failure is None and ms > 4630)
            assert counts["timely_correct"] == int(failure is None and ms <= 4630)
            assert report["elapsed_seconds"] == ms / 1000
            assert report["measurement"]["drain_seconds"] == max(0, (ms - 1000) / 1000)
            assert report["successful_journeys_per_second"] == round(int(failure is None) * 1000 / ms, 3)
            assert report["deadline_goodput_per_second"] == counts["timely_correct"]
            assert report["outcomes"] == {expected: 1}
            assert report["measurement"]["journey_deadline_ms"] == 4630
            assert "b" * 32 not in json.dumps(report)
    assert not journal.path.is_relative_to(output.parent)
    text = journal.path.read_text(encoding="utf8")
    assert "private-" not in text
    record = json.loads(text)
    assert sent == [record["offer_id"]]
    assert record["offer_index"] == 0 and record["measured"]
    assert record["run_id"] == "b" * 32 and record["job_id"] == "c" * 32
    assert record["tenant"] == TENANT.id and record["requester_id"] == "agent." + TENANT.agent
    assert record["revision"] == 7 and record["expected_sha256"] == EXPECTED
    assert record["polls"] == 1 and record["outcome"] == expected
    assert record["last_status"] == ("running" if failure else "succeeded")
    assert record["last_status_poll"] == (0 if failure else 1)
    assert record["last_http_status"] == (None if failure else 200)
    assert record["started_ns"] <= record["observed_at_ns"] <= record["finished_ns"]
    with pytest.raises(FileExistsError), WorkflowJournal(output, "p", "db", "h", "a", "i"):
        pass


def test_private_storage_requires_access_controls(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = private_directory(tmp_path / "report.json")
    if os.name == "nt":
        import subprocess

        # A denied ACL operation must abort before any private data is written.
        def denied(*args, **kwargs):
            raise PermissionError("access denied")

        monkeypatch.setattr(subprocess, "run", denied)
        with pytest.raises(PermissionError):
            private_directory(tmp_path / "report.json")
    else:
        path.chmod(0o755)
        with pytest.raises(ValueError, match="owner-only"):
            private_directory(tmp_path / "report.json")
