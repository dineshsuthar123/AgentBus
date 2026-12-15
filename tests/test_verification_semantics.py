"""A zero exit alone cannot establish that the required tests ran."""
from __future__ import annotations

import pytest

from agentbus.config import AgentBusConfig
from agentbus.execution.models import RunRecord, TaskSpec
from agentbus.execution.state_store import StateStore
from agentbus.runtime.verifier import Verifier
from agentbus.tools.runtime import build_managed_tool_runtime
from agentbus.tools.verification import classify_execution, summarize_execution


@pytest.mark.parametrize(("runner", "source", "flags", "outcome"), [
    ("pytest", "import pytest\ndef test_case(): pytest.xfail('expected')\n", [], "skipped"),
    ("pytest", "import pytest\ndef test_case(): pytest.skip('skip')\n", [], "skipped"),
    ("pytest", "def test_case(): pass\n", ["--collect-only"], "unavailable"),
    ("pytest", "def test_case(): pass\n", ["-qq"], "unavailable"),
    ("pytest", "def test_case(): assert 1 + 1 == 2\n", ["-q"], "passed"),
    ("unittest", ("import unittest\nclass T(unittest.TestCase):\n"
                 "    def test_case(self): self.assertEqual(1 + 1, 2)\n"), [], "passed"),
    ("unittest", ("import unittest\nclass T(unittest.TestCase):\n"
                 "    @unittest.expectedFailure\n    def test_case(self): self.fail()\n"), [], "skipped"),
])
def test_real_runner_direct_managed_and_persisted_outcomes(tmp_path, runner, source, flags, outcome):
    (tmp_path / "test_case.py").write_text(source, encoding="utf-8")
    config = AgentBusConfig(workspace_dir=str(tmp_path), state_dir=str(tmp_path / ".syndra"))
    store = StateStore(config.state_database_path)
    store.create_run_with_tasks(
        RunRecord(run_id="run", original_task="verify", model="deterministic", workspace=str(tmp_path)),
        [TaskSpec(task_id="task", title="Check", description="Run tests")],
    )
    command = ["python", "-B", "-m", runner, *flags]
    verifier = Verifier(config=config, command=command)
    direct = verifier.verify(require_command=True)
    assert direct["exit_code"] == 0, direct["output"]
    assert direct["status"] == outcome
    assert direct["passed"] is (outcome == "passed")
    for reused in (False, True):
        with build_managed_tool_runtime(
            workspace=tmp_path, state_store=StateStore(config.state_database_path),
        ) as runtime:
            value = verifier.verify(
                require_command=True, tool_runtime=runtime,
                run_id="run", task_id="task", invocation_key="same-candidate",
            )
        assert value["exit_code"] == 0, value["output"]
        assert value["passed"] is (outcome == "passed")
        assert value["verification"]["outcome"] == outcome
        assert value["verification"]["test_counts"] == direct["test_counts"]
        assert value["verification"]["reused"] is reused
    assert len(store.list_tool_invocations("run")) == 1


@pytest.mark.parametrize(("command", "stdout", "stderr", "expected"), [
    (["pytest"], "0 passed in 1s", "", "unavailable"),
    (["pytest"], "1 xpassed in 1s", "", "unavailable"),
    (["pytest"], "1 xfailed, 2 skipped in 1s", "", "skipped"),
    (["pytest"], "1 passed, 2 skipped in 1s", "", "passed"),
    (["pytest"], "1 passed, 2 failed in 1s", "", "failed"),
    (["pytest"], "1 passed, 1 error in 1s", "", "failed"),
    (["pytest", "--co"], "1 passed in 1s", "", "unavailable"),
    (["pytest"], "results are fine", "", "unavailable"),
    (["python", "-m", "unittest"], "", "Ran 0 tests in 0.000s\n\nOK", "unavailable"),
    (["python", "-m", "unittest"], "", "Ran 1 test in 0.1s\n\nOK (skipped=2)", "unavailable"),
    (["python", "-m", "unittest"], "", "Ran 2 tests in 0.1s\n\nOK (skipped=1)", "passed"),
    (["mvn", "test"], "BUILD SUCCESS", "", "unavailable"),
    (["mvn", "test"], "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 1", "", "passed"),
    (["mvn", "test"], "Tests run: 1, Failures: 0, Errors: 0, Skipped: 1", "", "skipped"),
    (["mvn", "test"], "1 passed in 1s", "", "unavailable"),
    (["npm", "test"], "# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0", "", "passed"),
    (["npm", "test"], "# tests 0\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0", "", "unavailable"),
    (["cargo", "test"], ("test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "
                        "0 filtered out; finished in 0.01s"), "", "passed"),
])
def test_positive_counts_must_match_the_selected_runner(command, stdout, stderr, expected):
    assert classify_execution(command, *summarize_execution(stdout, stderr)) == expected
    assert classify_execution(command, *summarize_execution(stdout, stderr, truncated=True)) == "unavailable"

def test_surefire_reactor_keeps_success_skip_and_failure_separate():
    log = ("[INFO] Tests run: 1, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s -- FirstTest\n"
           "[INFO] Tests run: 1, Failures: 0, Errors: 0, Skipped: 0\n"
           "[WARNING] Tests run: 2, Failures: 0, Errors: 0, Skipped: 2\n")
    fmt, counts = summarize_execution(log, "")
    assert counts == {"passed": 1, "failed": 0, "errors": 0, "skipped": 2}
    assert classify_execution(["mvn", "test"], fmt, counts) == "passed"
    fail = "[ERROR] Tests run: 1, Failures: 1, Errors: 0, Skipped: 0\n"
    assert classify_execution(["mvn", "test"], *summarize_execution(fail + log, "")) == "failed"
    assert summarize_execution(log, "", truncated=True) == (None, {})
