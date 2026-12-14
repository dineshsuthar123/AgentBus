"""Final review must use durable verifier facts without disclosing process output."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agentbus.agents.reviewer import ReviewerAgent
from agentbus.config import AgentBusConfig
from agentbus.execution.models import RunRecord, RunStatus, TaskSpec
from agentbus.execution.state_store import StateStore
from agentbus.runtime.orchestrator import MultiAgentOrchestrator
from agentbus.runtime.verifier import Verifier, _display_command
from agentbus.tools.records import _pytest_counts
from agentbus.tools.runtime import build_managed_tool_runtime


def _git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True,
    ).stdout.strip()


class _Plan:
    def plan(self, **kwargs):
        return {
            "goal": "Add tests",
            "steps": [{
                "id": "step-1", "title": "Test", "description": "Add coverage",
                "risk": "low", "execution_kind": "implementation",
                "required_capabilities": ["filesystem.write", "filesystem.create"],
                "expected_outputs": ["test_example.py"],
            }],
            "test_strategy": "Run pytest",
            "done_criteria": ["Regression passes"],
        }


class _Coder:
    def __init__(self, root):
        self.root = root

    def execute(self, **kwargs):
        (self.root / "test_example.py").write_text(
            "from pathlib import Path\n"
            "def test_new():\n"
            "    with Path('.syndra/calls').open('a') as stream:\n"
            "        stream.write('X')\n"
            "    print('private-' + 'stdout-marker')\n"
            "    assert 1 + 1 == 2\n",
            encoding="utf-8",
        )
        return "Added a regression."


class _Review:
    def __init__(self, approve):
        self.approve = approve
        self.prompts = []

    def generate_json(self, prompt, **kwargs):
        self.prompts.append(prompt)
        assert "private-stdout-marker" not in prompt
        assert "No test output available" not in prompt
        assert "2 passed" in prompt
        return {
            "approved": self.approve, "issues": [],
            "summary": "Reviewed", "required_fixes": [] if self.approve else ["Fix coverage"],
        }


def _pending_review(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Verification")
    _git(root, "config", "user.email", "verification@example.invalid")
    (root / "test_old.py").write_text("def test_old(): pass\n", encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\naddopts = -s\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    config = AgentBusConfig(
        workspace_dir=str(root), state_dir=str(root / ".syndra"),
        runs_dir=str(root / ".syndra/runs"), provider_name="deterministic",
    )
    model = _Review(True)
    runner = MultiAgentOrchestrator(
        config=config, planner=_Plan(), coder=_Coder(root),
        reviewer=ReviewerAgent(config=config, model=model),
    )
    run_id = runner.create_durable_run("Add a regression")
    with runner._durable_engine(run_id) as engine:
        report = engine.run_until_blocked(run_id)
    assert report.status == RunStatus.WAITING_FOR_REVIEW, report.task_failures
    assert len(model.prompts) == 1
    return config, run_id


@pytest.mark.parametrize("mode", ["approve", "reject", "drift", "command", "missing", "counts"])
def test_final_review_uses_the_persisted_candidate_once(tmp_path, mode):
    config, run_id = _pending_review(tmp_path)
    root = config.workspace_path
    head = _git(root, "rev-parse", "HEAD")
    if mode == "drift":
        (root / "test_example.py").write_text("def test_different(): pass\n", encoding="utf-8")
    model = _Review(mode == "approve")
    runner = MultiAgentOrchestrator(
        config=config, reviewer=ReviewerAgent(config=config, model=model),
    )
    if mode == "command":
        runner.verifier.command = ["python", "-m", "pytest", "test_old.py"]
    elif mode == "missing":
        with sqlite3.connect(config.state_database_path) as db:
            db.execute("UPDATE tool_invocations SET safe_result_json=NULL")
    elif mode == "counts":
        with sqlite3.connect(config.state_database_path) as db:
            metadata = json.loads(db.execute("SELECT metadata_json FROM attempts").fetchone()[0])
            metadata["verification_evidence"]["verification"]["test_counts"]["passed"] += 1
            db.execute("UPDATE attempts SET metadata_json=?", (json.dumps(metadata),))
    report = runner.resume_durable(run_id)
    store = runner.state_store
    assert (root / ".syndra/calls").read_text() == "X"
    record, = store.list_tool_invocations(run_id)
    if mode in {"command", "missing", "counts"}:
        assert report.status == RunStatus.FAILED and not model.prompts
        assert report.verifier_status == "unavailable"
        return
    assert record.safe_result.stdout == record.safe_result.stderr == ""
    assert "private-stdout-marker" not in record.safe_result.model_dump_json()
    assert _git(root, "rev-parse", "HEAD") == head
    if mode == "drift":
        assert report.status == RunStatus.FAILED and not model.prompts
        assert report.verifier_status == "source_changed_after_verification"
        return
    assert len(model.prompts) == 1
    assert report.status == (RunStatus.SUCCEEDED if mode == "approve" else RunStatus.FAILED)
    assert report.reviewer_status == ("approved" if mode == "approve" else "rejected")
    final = store.get_run(run_id).metadata["final_review"]["review_evidence"]
    first = store.list_attempts(run_id, "step-1")[0].metadata["verification_evidence"]
    proof = final["verification"]
    assert proof["candidate_identity_sha256"] == final["candidate"]["identity_sha256"]
    assert proof["reused"] is True and first["verification"]["reused"] is False
    assert proof["result_sha256"] == first["verification"]["result_sha256"]
    assert proof["invocation_id"] == record.invocation_id
    assert proof["invocation_revision"] == record.invocation_revision
    assert proof["execution_status"] == "succeeded" and proof["exit_code"] == 0
    assert proof["command"] == ["python", "-B", "-m", "pytest", "-p", "no:cacheprovider"]
    assert proof["test_counts"] == {"passed": 2}
    assert proof["raw_output_omitted"] and len(json.dumps(proof)) < 1500
    assert proof["result_sha256"] in model.prompts[0]
    from agentbus.control.services import ControlQueryService
    public = ControlQueryService(config).report(run_id).report["final_verification"]
    for key in ("test_counts", "candidate_identity_sha256", "command", "result_sha256", "invocation_id"):
        assert public[key] == proof[key]
    assert "private-stdout-marker" not in json.dumps(public)


def _verify(config, key, target=None):
    command = ["python", "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q"]
    if target:
        command.append(target)
    with build_managed_tool_runtime(
        workspace=config.workspace_path, state_store=StateStore(config.state_database_path),
    ) as runtime:
        return Verifier(config=config, command=command).verify(
            tool_runtime=runtime, run_id="run", task_id="task", invocation_key=key,
        )


def test_distinct_commands_survive_process_restart_and_invalid_results_block(tmp_path):
    config = AgentBusConfig(workspace_dir=str(tmp_path), state_dir=str(tmp_path / ".syndra"))
    store = StateStore(config.state_database_path)
    store.create_run_with_tasks(
        RunRecord(run_id="run", original_task="verify", model="deterministic", workspace=str(tmp_path)),
        [TaskSpec(task_id="task", title="Check", description="Run tests")],
    )
    for name in ("first", "second"):
        (tmp_path / f"test_{name}.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    first = _verify(config, "targeted", "test_first.py")["verification"]
    full = _verify(config, "full")["verification"]
    assert first["test_counts"] == {"passed": 1}
    assert full["test_counts"] == {"passed": 2}
    assert first["command_sha256"] != full["command_sha256"]
    assert not full["reused"]
    code = """
import json, runpy, sys
from agentbus.config import AgentBusConfig
check = runpy.run_path(sys.argv[1])['_verify']
config = AgentBusConfig(workspace_dir=sys.argv[2], state_dir=sys.argv[3])
print(json.dumps(check(config, 'full')['verification']))
"""
    restarted = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", code, str(Path(__file__).resolve()),
         str(tmp_path), str(tmp_path / ".syndra")],
        cwd=tmp_path, capture_output=True, check=True,
    )
    assert json.loads(restarted.stdout) == {**full, "reused": True}
    assert len(store.list_tool_invocations("run")) == 2
    # Corrupt only this disposable store, one independent mutation at a time.
    saved = store.get_tool_invocation("run", full["invocation_id"]).safe_result
    for change in ("missing", "malformed", "false", "no_exit", "nonzero", "cancelled",
                   "wrong_id", "counts", "format", "truncated", "bool_count"):
        value = saved.model_dump(mode="json")
        facts = value["structured_output"]["verification"]
        if change == "missing":
            del value["structured_output"]["verification"]
        elif change == "malformed":
            facts["passed"] = "true"
        elif change == "false":
            facts["passed"] = False
        elif change == "no_exit":
            value["exit_code"] = None
        elif change == "nonzero":
            value["exit_code"] = 2
        elif change == "cancelled":
            value["cancellation"]["requested"] = True
        elif change == "counts":
            facts["test_counts"] = {}
        elif change == "bool_count":
            facts["test_counts"] = {"passed": True}
        elif change == "format":
            facts["summary_format"] = "unittest"
        elif change == "truncated":
            facts["stdout_truncated"] = True
        else:
            value["invocation_id"] = "another"
        with sqlite3.connect(config.state_database_path) as db:
            db.execute("UPDATE tool_invocations SET safe_result_json=? WHERE invocation_id=?",
                       (json.dumps(value), full["invocation_id"]))
        assert _verify(config, "full")["passed"] is False, change
    (tmp_path / "test_skip.py").write_text(
        "import pytest\ndef test_skip(): pytest.skip('not applicable')\n", encoding="utf-8",
    )
    skipped = _verify(config, "skip", "test_skip.py")
    assert skipped["skipped"] and not skipped["passed"]
    assert skipped["verification"]["test_counts"] == {"skipped": 1}
    (tmp_path / "test_fail.py").write_text("def test_bad(): assert False\n", encoding="utf-8")
    for _ in range(2):
        failed = _verify(config, "failure", "test_fail.py")
        assert failed["verification"]["outcome"] == "failed" and not failed["passed"]


def test_only_bounded_recognizable_counts_and_safe_command_arguments_are_shown():
    assert _pytest_counts("secret\n=== 12 passed, 2 skipped in 0.49s ===") == {
        "passed": 12, "skipped": 2,
    }
    assert _pytest_counts("1 passed in 1s\nmore output") == {}
    assert _pytest_counts("arbitrary 2 passed in 1s") == {}
    assert _pytest_counts("2 passed, 1 passed in 1s") == {}
    display, truncated = _display_command(
        ["pytest", "--api-key", "private-value", "--token=private-value", "x" * 1000]
    )
    assert truncated and "private-value" not in str(display)

def test_undetected_command_cannot_be_a_successful_execution(tmp_path):
    verifier = Verifier(config=AgentBusConfig(workspace_dir=str(tmp_path)))
    for required in (False, True):
        result = verifier.verify(require_command=required)
        assert result["passed"] is False
        assert result["status"] == "unavailable"
        assert result["exit_code"] is None
