from contextlib import nullcontext
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from agentbus.config import AgentBusConfig
from agentbus.execution.cancellation import CancellationToken
from agentbus.execution.models import FailureCategory
from agentbus.execution.retry import TaskExecutionError
from agentbus.repo.test_detection import TestCommandDetector
from agentbus.security.redaction import redact_diagnostic_text
from agentbus.tools.command import CommandTools
from agentbus.tools.dispatcher import ToolDispatchResponse
from agentbus.tools.protocol import (
    ToolCapabilityName,
    ToolInvocationStatus,
    ToolResourceBudget,
    sha256_json,
)
from agentbus.tools.records import (
    VerificationSummary,
    approval_request_scope_sha256,
    policy_decision_sha256,
)
from agentbus.tools.runtime import ManagedToolRuntime
from agentbus.tools.verification import classify_execution, summarize_execution


def _display_command(command: list[str]) -> tuple[list[str], bool]:
    """Redact display arguments only. Exact execution uses the original argv."""
    safe = []
    hide_next = False
    truncated = len(command) > 24
    for arg in command[:24]:
        flag, separator, _ = arg.partition("=")
        sensitive = re.fullmatch(
            r"(?i)--?(?:.*[-_])?(?:password|token|secret|key|authorization|credential|cookie)",
            flag,
        )
        if hide_next or (sensitive and separator):
            safe.append("[REDACTED]")
        else:
            safe.append(redact_diagnostic_text(arg, max_chars=256) or "")
        truncated |= len(arg) > 256
        hide_next = bool(sensitive and not separator) or arg == "-c"
    return safe, truncated


def _managed_evidence(
    response: ToolDispatchResponse, command: list[str],
) -> dict[str, Any]:
    """Use the same allowlisted facts on initial dispatch and after restart."""
    record = response.record
    saved = record.safe_result
    result = response.result
    invocation = response.invocation
    # An approval continuation can replay a request but execute it for the first time.
    reused = response.replayed and response.audit is None and saved is not None
    facts = None
    if saved is not None and saved.structured_output.get("persisted_summary") is True:
        try:
            facts = VerificationSummary.model_validate(
                saved.structured_output.get("verification"), strict=True,
            )
        except ValueError:
            # Older hash-only summaries cannot establish a positive result.
            pass
    counts = facts.test_counts if facts else {}
    outcome = "unavailable"
    if record.status in {
        ToolInvocationStatus.FAILED, ToolInvocationStatus.TIMED_OUT,
        ToolInvocationStatus.DENIED, ToolInvocationStatus.CANCELLED,
    }:
        outcome = "failed"
    elif (
        facts is not None and saved is not None and result is not None
        and record.tool_name == "test.execute" and record.caller_role == "verifier"
        and record.status == ToolInvocationStatus.SUCCEEDED
        and not record.cancellation.requested
        and all(
            item.invocation_id == invocation.invocation_id
            and item.invocation_revision == invocation.invocation_revision
            for item in (record, saved, result)
        )
        and all(
            item.status == ToolInvocationStatus.SUCCEEDED
            and not item.cancellation.requested and not item.timed_out
            and item.error is None and type(item.exit_code) is int
            for item in (saved, result)
        )
    ):
        if saved.exit_code != 0 or result.exit_code != 0 or facts.passed is False:
            outcome = "failed"
        elif facts.skipped:
            outcome = "skipped"
        elif facts.stdout_truncated or facts.stderr_truncated:
            outcome = "unavailable"
        elif facts.passed is True and (
            result == saved if reused else result.structured_output.get("passed") is True
        ):
            outcome = classify_execution(command, facts.summary_format, counts)
    display, truncated = _display_command(command)
    summary = ", ".join(f"{value} {key}" for key, value in counts.items())
    return {
        "command": display,
        "command_truncated": truncated,
        "command_sha256": sha256_json(command),
        "invocation_id": record.invocation_id,
        "invocation_revision": record.invocation_revision,
        "result_sha256": sha256_json(saved.model_dump(mode="json")) if saved else None,
        "execution_status": record.status.value,
        "exit_code": result.exit_code if result else None,
        "outcome": outcome,
        "reused": reused,
        "test_counts": counts,
        "summary_format": facts.summary_format if facts else None,
        "summary": summary or f"Verification {outcome}. No reliable test counts available.",
        "stdout_truncated": facts.stdout_truncated if facts else None,
        "stderr_truncated": facts.stderr_truncated if facts else None,
        "raw_output_omitted": True,
    }


def review_verification(
    result: dict[str, Any], candidate_identity: str | None,
) -> dict[str, Any]:
    """Attach the reviewed source identity without copying process streams."""
    facts = result.get("verification")
    if not isinstance(facts, dict):
        # Analysis-only runs and injected verifiers have no managed invocation.
        command, truncated = _display_command(result.get("command") or [])
        if result.get("skipped"):
            outcome = "skipped"
        elif result.get("status") == "unavailable" or "passed" not in result:
            outcome = "unavailable"
        else:
            outcome = "passed" if result.get("passed") is True else "failed"
        facts = {
            "command": command,
            "command_truncated": truncated,
            "exit_code": result.get("exit_code"),
            "outcome": outcome,
            "execution_status": result.get("status") or outcome,
            "summary": redact_diagnostic_text(result.get("reason"), max_chars=512),
        }
    return {**facts, "candidate_identity_sha256": candidate_identity}


def review_output(proof: dict[str, Any]) -> str:
    return json.dumps(proof, sort_keys=True, ensure_ascii=False)


def verifier_invocation_id(run_id: str, task_id: str, key: str) -> str:
    digest = hashlib.sha256(
        f"{run_id}\0{task_id}\0verifier:{key}".encode("utf-8")
    ).hexdigest()[:40]
    return f"tool-{digest}"


class VerifierContinuationError(TaskExecutionError):
    """Signals that resumed verifier identity no longer matches safely."""

    def __init__(self, message: str):
        super().__init__(
            message,
            category=FailureCategory.RESUMABILITY_FAILURE,
            retryable=False,
        )


class Verifier:
    def __init__(
        self,
        config: AgentBusConfig | None = None,
        command: list[str] | None = None,
        command_tools: CommandTools | None = None,
        test_detector: TestCommandDetector | None = None,
        cancellation: CancellationToken | None = None,
    ):
        self.config = config or AgentBusConfig.from_env()
        self.workspace = self.config.workspace_path
        self.command = command
        self.test_detector = test_detector or TestCommandDetector(
            workspace=str(self.workspace)
        )
        self.command_tools = command_tools or CommandTools(
            workspace=str(self.workspace),
            timeout_seconds=self.config.command_timeout_seconds,
        )
        self.cancellation = cancellation

    def verify(
        self,
        *,
        require_command: bool = False,
        tool_runtime: ManagedToolRuntime | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        invocation_key: str = "verification",
        workspace_trusted: bool = True,
        provider_consented: bool = True,
        resource_budget: ToolResourceBudget | None = None,
        expected_command_sha256: str | None = None,
    ) -> dict[str, Any]:
        self._checkpoint("before-detection")
        detection = None
        command = self.command
        auto_detected = command is None

        if command is None:
            detection = self.test_detector.detect()
            command = detection.get("command")
        self._checkpoint("after-detection")

        if command is None:
            return {
                "command": [],
                "exit_code": None,
                "passed": False,
                "status": "unavailable",
                "skipped": False,
                "stdout": "No tests detected.",
                "stderr": "",
                "output": "No tests detected.",
                "reason": (
                    (
                        "Final verification requires a detected or configured test "
                        "command."
                        if require_command
                        else detection.get("reason", "No test command detected")
                    )
                    if detection
                    else "No test command detected"
                ),
            }

        execution_command = list(command)
        pytest_cache_disabled = False
        if auto_detected and command == ["python", "-m", "pytest"]:
            execution_command = [
                "python",
                "-B",
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
            ]
            pytest_cache_disabled = True
        command_sha256 = sha256_json(execution_command)
        if (
            expected_command_sha256 is not None
            and command_sha256 != expected_command_sha256
        ):
            raise VerifierContinuationError(
                "Verifier command changed while exact tool approval was suspended."
            )
        executable = Path(execution_command[0]).name.lower().replace(".exe", "")
        python_verification = executable in {"python", "python3", "pytest"}
        environment_overrides = (
            {"PYTHONDONTWRITEBYTECODE": "1"} if python_verification else None
        )
        if tool_runtime is not None:
            if run_id is None or task_id is None:
                raise ValueError(
                    "Managed verification requires explicit run and task IDs."
                )
            return self._verify_managed(
                execution_command,
                detection=detection,
                tool_runtime=tool_runtime,
                run_id=run_id,
                task_id=task_id,
                invocation_key=invocation_key,
                workspace_trusted=workspace_trusted,
                provider_consented=provider_consented,
                resource_budget=(
                    resource_budget or self.config.tool_resource_budget
                ),
                python_verification=python_verification,
                pytest_cache_disabled=pytest_cache_disabled,
            )
        operation = (
            self.cancellation.operation(
                "verifier.command",
                source="verifier",
                interruptible=False,
            )
            if self.cancellation is not None
            else nullcontext()
        )
        with operation:
            result = self.command_tools.run_command_result(
                execution_command,
                environment_overrides=environment_overrides,
            )
        self._checkpoint("after-command")
        summary_format, counts = summarize_execution(
            result["stdout"], result["stderr"],
            truncated=bool(
                result.get("stdout_truncated") or result.get("stderr_truncated")
                or result["stdout"].endswith("[truncated]") or result["stderr"].endswith("[truncated]")
            ),
        )
        status = "failed"
        if result.get("passed") is True and type(result.get("exit_code")) is int and result["exit_code"] == 0:
            status = classify_execution(execution_command, summary_format, counts)
        return {
            "command": result["command"],
            "exit_code": result["exit_code"],
            "passed": status == "passed",
            "skipped": status == "skipped",
            "status": status,
            "test_counts": counts,
            "summary_format": summary_format,
            "stdout": result["stdout"],
            "stderr": result["stderr"],
            "output": result["output"],
            "reason": (
                detection.get("reason", "Explicit verifier command")
                if detection
                else "Explicit verifier command"
            ),
            "artifact_suppression_active": python_verification,
            "pytest_cache_disabled": pytest_cache_disabled,
        }

    def _verify_managed(
        self,
        command: list[str],
        *,
        detection: dict[str, Any] | None,
        tool_runtime: ManagedToolRuntime,
        run_id: str,
        task_id: str,
        invocation_key: str,
        workspace_trusted: bool,
        provider_consented: bool,
        resource_budget: ToolResourceBudget,
        python_verification: bool,
        pytest_cache_disabled: bool,
    ) -> dict[str, Any]:
        arguments = {
            "executable": command[0],
            "arguments": command[1:],
        }
        idempotency_key = f"verifier:{invocation_key}"
        call = tool_runtime.prepare_model_call(
            tool_name="test.execute",
            arguments=arguments,
            expected_capabilities=(
                ToolCapabilityName.TEST_EXECUTE,
                ToolCapabilityName.PROCESS_EXECUTE,
            ),
            run_id=run_id,
            task_id=task_id,
            caller_role="verifier",
            workspace_trusted=workspace_trusted,
            provider_consented=provider_consented,
            timeout_seconds=float(self.config.command_timeout_seconds),
            idempotency_key=idempotency_key,
            resource_budget=resource_budget,
        )
        response = tool_runtime.invoke(
            call,
            run_id=run_id,
            task_id=task_id,
            caller_role="verifier",
            workspace_trusted=workspace_trusted,
            provider_consented=provider_consented,
            resource_budget=resource_budget,
            invocation_id=verifier_invocation_id(run_id, task_id, invocation_key),
        )
        result = response.result
        evidence = _managed_evidence(response, command)
        tool_approval: dict[str, Any] | None = None
        if response.awaiting_approval:
            request = response.approval_request
            policy = response.record.policy_decision
            if request is None or policy is None or response.record.approval_id is None:
                raise RuntimeError(
                    "Managed verifier approval omitted its persisted exact identity."
                )
            tool_approval = {
                "approval_id": response.record.approval_id,
                "approval_request_sha256": approval_request_scope_sha256(request),
                "invocation_id": response.record.invocation_id,
                "invocation_revision": response.record.invocation_revision,
                "invocation_sha256": response.record.invocation_sha256,
                "operation_sha256": response.record.operation_sha256,
                "arguments_sha256": response.record.arguments_sha256,
                "capability_fingerprint": response.record.capability_fingerprint,
                "policy_identity_sha256": policy_decision_sha256(policy),
                "tool_name": response.record.tool_name,
                "tool_version": response.record.tool_version.model_dump(mode="json"),
            }
            output = "Verification is awaiting exact tool approval."
            stdout = ""
            stderr = ""
            exit_code = None
            passed = False
            status = "awaiting_tool_approval"
        elif result is None:
            output = "Verification tool has not reached a terminal state."
            stdout = ""
            stderr = ""
            exit_code = None
            passed = False
            status = "in_progress" if response.in_progress else "unavailable"
        else:
            stdout = result.stdout
            stderr = result.stderr
            output = stdout
            if stderr:
                output = f"{output}\n{stderr}" if output else stderr
            exit_code = result.exit_code
            status = evidence["outcome"]
            passed = status == "passed"
            if not output:
                output = evidence["summary"]
        self._checkpoint("after-command")
        return {
            "command": evidence["command"],
            "verification": evidence,
            "skipped": status == "skipped",
            "exit_code": exit_code,
            "passed": passed,
            "status": status,
            "stdout": stdout,
            "stderr": stderr,
            "output": output,
            "reason": (
                detection.get("reason", "Explicit verifier command")
                if detection
                else "Explicit verifier command"
            ),
            "artifact_suppression_active": python_verification,
            "pytest_cache_disabled": pytest_cache_disabled,
            "tool_invocation_id": response.invocation.invocation_id,
            "tool_invocation_revision": response.invocation.invocation_revision,
            "tool_invocation_replayed": response.replayed,
            "command_sha256": sha256_json(command),
            "tool_approval": tool_approval,
        }

    def _checkpoint(self, stage: str) -> None:
        if self.cancellation is not None:
            self.cancellation.checkpoint("verifier", stage=stage)
