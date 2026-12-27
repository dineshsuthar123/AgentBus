from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import enterprise_workflow_snapshot as capture
from scripts import qualification_enterprise as qualification
from scripts.enterprise_patroni_acceptance import Laboratory

PROJECT = "syndra-enterprise-load-1234abcd"
STORAGE = "syndra-patroni-qualification-1234abcdef01"
IDENTITY = {"tenant": "benchmark-alpha", "requester_id": "agent.a", "revision": 7,
            "definition_id": "load-digest", "offer_id": "0" * 32}
RUN, JOB = "1" * 32, "2" * 32


@pytest.fixture
def private(tmp_path, monkeypatch):
    path = tmp_path / "private"
    path.mkdir()
    monkeypatch.setattr(capture, "private_directory", lambda _output: path)
    return path


def observation(folder, database="syndra", **changes):
    item = {**IDENTITY, "project": PROJECT, "database": database, "run_id": RUN, "job_id": JOB,
            "outcome": "workflow_not_observed", **changes}
    (folder / "workflow-observations.jsonl").write_bytes(json.dumps(item).encode() + b"\n")


def state(database="syndra"):
    return {
        "database": database, "read_only": "on", "standby": False, "captured_at": "2026-03-03T10:00:00Z",
        "runs": [{**IDENTITY, "run_id": RUN, "status": "succeeded"}],
        "jobs": [{"tenant": IDENTITY["tenant"], "job_id": JOB, "status": "succeeded", "run_id": RUN,
                  "matched": True, "requester_id": IDENTITY["requester_id"]},
                 {"status": "queued", "run_id": None, "future": True},
                 {"status": "running", "run_id": None, "lease_expires_at": "2026-03-03T10:00:30Z"}],
        "attempts": [{"job_id": JOB, "attempt": 1, "status": "succeeded", "fence": 1}],
        "audit": [{"kind": "runtime.workflow.queued", "tenant": IDENTITY["tenant"], "target_id": RUN,
                   "actor_id": IDENTITY["requester_id"], "sequence": 4}],
    }


def receipt(folder):
    return json.loads((folder / "cleanup.jsonl").read_text().splitlines()[-1])


@pytest.mark.parametrize("acknowledged", [True, False])
def test_final_state_is_separate_from_measurement_and_includes_non_ready_jobs(private, acknowledged):
    events = []
    data = state()

    def query():
        events.append("query")
        return data

    with capture.retain_trial(private / "report.json", PROJECT, "syndra",
                              stop=lambda: events.append("stop"), query=query):
        events.append("load")
        observation(private, run_id=RUN if acknowledged else None, job_id=JOB if acknowledged else None)
    assert events == ["load", "stop", "query"]
    record = receipt(private)
    assert record["phase"] == "post_measurement" and record["reconciliation_seconds"] >= 0
    assert record["decision"] == "cleanup_authorized"
    assert record["job_counts"] == {"succeeded": 1, "queued_future": 1, "running": 1}
    saved = (private / "workflow-state.json").read_bytes()
    assert hashlib.sha256(saved).hexdigest() == record["snapshot_sha256"]
    assert json.loads(saved)["state"] == data
    journal = (private / "workflow-observations.jsonl").read_bytes()
    assert hashlib.sha256(journal).hexdigest() == record["observations_sha256"]
    assert json.loads(journal)["outcome"] == "workflow_not_observed"


@pytest.mark.parametrize("changes", [
    {"tenant": "benchmark-beta"}, {"offer_id": "9" * 32}, {"run_id": "3" * 32},
    {"requester_id": "agent.b"}, {"definition_id": "different"}, {"revision": 8},
    {"job_id": "4" * 32}, {"database": "load_case_2"}, {"project": "syndra-enterprise-load-11223344"},
])
def test_foreign_identity_preserves_state(private, changes):
    with pytest.raises(RuntimeError, match="Preserve"), capture.retain_trial(
        private / "report.json", PROJECT, "syndra", stop=lambda: None, query=state,
    ):
        observation(private, **changes)
    assert receipt(private)["decision"] == "preserve_capture_failed"


def test_interrupted_driver_still_captures_and_keeps_the_volume(private):
    with pytest.raises(KeyboardInterrupt), capture.retain_trial(
        private / "report.json", PROJECT, "syndra", stop=lambda: None, query=state,
    ):
        observation(private)
        raise KeyboardInterrupt
    assert receipt(private)["decision"] == "preserve_driver_failed"
    assert (private / "workflow-state.json").is_file()


@pytest.mark.parametrize("fault", ["query", "readback", "audit", "standby", "journal", None])
def test_patroni_outer_shutdown_obeys_snapshot_result(private, monkeypatch, fault):
    lab = Laboratory.__new__(Laboratory)
    calls = []
    lab.project = STORAGE
    lab.command = lambda *args, **kwargs: calls.append(args)
    data = state("load_case_1")

    def execute(sql):
        calls.append(sql)
        if fault == "query":
            raise ValueError("private connection string")
        return SimpleNamespace(fetchone=lambda: {"snapshot": data})

    lab.connect = lambda database: nullcontext(SimpleNamespace(execute=execute))
    if fault == "readback":
        monkeypatch.setattr(Path, "read_bytes", lambda _path: b"corrupt")
    if fault == "audit":
        data["audit"] = []
    if fault == "standby":
        data["standby"] = True
    expected = pytest.raises(RuntimeError, match="Preserve") if fault else nullcontext()
    with expected:
        try:
            with capture.patroni_trial(lab, private / "report.json", PROJECT, "load_case_1",
                                       stop=lambda: calls.append("stop producers")):
                if fault != "journal":
                    observation(private, database="load_case_1")
        finally:
            lab.shutdown()
    assert calls[0] == "stop producers" and "READ ONLY" in calls[1]
    assert calls[-1] == (("stop",) if fault else ("down", "--volumes", "--remove-orphans"))
    record = receipt(private)
    assert record["storage_project"] == STORAGE and record["database"] == "load_case_1"
    assert record["decision"] == ("preserve_capture_failed" if fault else "cleanup_authorized")
    assert "private connection" not in json.dumps(record)


@pytest.mark.parametrize("failure", [False, True])
def test_local_capture_runs_before_volume_removal(private, tmp_path, monkeypatch, failure):
    calls = []
    monkeypatch.setattr(qualification.secrets, "token_hex", lambda size: "1234abcd")

    def command(*args, **kwargs):
        if "scripts.enterprise_mixed_load" in args:
            calls.append("driver")
            observation(private)
            Path(args[args.index("--output") + 1]).write_text("{}")
            return ""
        assert args[:4] == ("docker", "compose", "-p", PROJECT)
        op = args[args.index("telemetry") + 1]
        calls.append(op)
        if op == "exec":
            assert "-T" in args and "db" in args and "ON_ERROR_STOP=1" in args
            assert "READ ONLY" in args[-1] and "runtime_attempts" in args[-1]
            assert "payload" not in args[-1] and "credential" not in args[-1]
            return "malformed" if failure else json.dumps(state())
        if op == "down":
            assert receipt(private)["decision"] == "cleanup_authorized"
            assert args[-1] == "--volumes"
        return ""

    monkeypatch.setattr(qualification, "cmd", command)
    monkeypatch.setattr(qualification, "_observed", lambda *args: {})
    monkeypatch.setattr(qualification, "evaluate", lambda *args, **kwargs: {})
    with pytest.raises(RuntimeError, match="Preserve") if failure else nullcontext():
        qualification.local(tmp_path, "a" * 40, {}, {"service": "test-service", "studio": "test-studio"},
                            {"service": {}}, 1)
    assert calls == ["up", "driver", "stop", "exec", "stop" if failure else "down"]


def test_foreign_project_is_rejected_before_start(private):
    with pytest.raises(ValueError, match="unique"), capture.retain_trial(
        private / "report.json", "unowned", "syndra", stop=lambda: pytest.fail(), query=state,
    ):
        pytest.fail()
    assert not list(private.iterdir())
