from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import site
import subprocess
import sys
import tempfile
import time
import venv
import zipfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable

from syndra import __version__
from agentbus.control.registry import process_is_running
from agentbus.release_packaging import audit_distributions
from agentbus.security.redaction import redact_text


_TEMP_PREFIX = "syndra-product-acceptance-"
_REPEAT_TEMP_PREFIX = "syndra-product-repetitions-"
MAX_CLEAN_INSTALL_REPETITIONS = 10
_OWNER_FILE = ".syndra-product-acceptance.json"
_PRODUCT_EXTRAS = ("ide", "mcp")


class AcceptanceKind(StrEnum):
    PRODUCT = "product"
    BETA = "beta"
    RC = "release-candidate"


RC_ACCEPTANCE_STEPS = (
    "package_build",
    "package_audit",
    "clean_install",
    "migration_verification",
    "setup",
    "doctor",
    "deterministic_quickstart",
    "repository_index",
    "managed_tool_workflow",
    "scoped_approval",
    "cancellation",
    "daemon_restart",
    "offline_replay",
    "trace_integrity",
    "hostile_mcp",
    "adversarial_path",
    "support_bundle_privacy",
    "reliability_smoke",
    "performance_smoke",
    "cleanup",
    "uninstall",
    "process_worktree_leak_check",
)


@dataclass(frozen=True)
class AcceptanceStep:
    name: str
    status: str
    detail: str
    duration_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "duration_seconds": round(self.duration_seconds, 3),
        }


@dataclass(frozen=True)
class CleanInstallAcceptanceReport:
    kind: AcceptanceKind
    ok: bool
    version: str
    duration_seconds: float
    steps: tuple[AcceptanceStep, ...]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "ok": self.ok,
            "version": self.version,
            "duration_seconds": round(self.duration_seconds, 3),
            "steps": [step.to_dict() for step in self.steps],
            "error": self.error,
            "fresh_virtual_environment": True,
            "wheel_install": True,
            "package_audit": self.kind != AcceptanceKind.PRODUCT,
            "release_candidate": self.kind == AcceptanceKind.RC,
            "editable_install": False,
            "dependency_extras": list(_PRODUCT_EXTRAS),
            "repository_pythonpath_used": False,
            "provider": "deterministic",
            "provider_calls": 0,
            "network_used": False,
            "external_security_targets_contacted": 0,
            "published": False,
        }


@dataclass(frozen=True)
class RepeatedCleanInstallAcceptanceReport:
    kind: AcceptanceKind
    requested_repetitions: int
    reports: tuple[CleanInstallAcceptanceReport, ...]
    duration_seconds: float
    state_leak_iterations: tuple[int, ...] = ()

    @property
    def ok(self) -> bool:
        return (
            len(self.reports) == self.requested_repetitions
            and not self.state_leak_iterations
            and all(report.ok for report in self.reports)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "ok": self.ok,
            "version": __version__,
            "duration_seconds": round(self.duration_seconds, 3),
            "repetitions_requested": self.requested_repetitions,
            "repetitions_completed": len(self.reports),
            "runs": [report.to_dict() for report in self.reports],
            "cross_run_state_leak_detected": bool(self.state_leak_iterations),
            "state_leak_iterations": list(self.state_leak_iterations),
            "fresh_virtual_environment": True,
            "wheel_install": True,
            "editable_install": False,
            "dependency_extras": list(_PRODUCT_EXTRAS),
            "repository_pythonpath_used": False,
            "provider": "deterministic",
            "provider_calls": 0,
            "network_used": False,
            "external_security_targets_contacted": 0,
            "published": False,
        }


class AcceptanceCommandError(RuntimeError):
    pass


def acceptance_step_names(kind: AcceptanceKind | str) -> tuple[str, ...]:
    selected = AcceptanceKind(kind)
    common = (
        "package_build",
        "fresh_environment",
        "wheel_install",
        "installed_origin",
        "version",
        "doctor",
        "setup",
        "demo_repository",
        "daemon_start",
        "repository_index",
        "quickstart",
        "deterministic_task",
        "final_report",
        "offline_replay",
        "daemon_stop",
        "cleanup",
        "leak_check",
        "uninstall",
    )
    if selected == AcceptanceKind.PRODUCT:
        return common
    if selected == AcceptanceKind.RC:
        return RC_ACCEPTANCE_STEPS
    return (
        "package_build",
        "package_audit",
        "fresh_environment",
        "wheel_install",
        "installed_origin",
        "version",
        "doctor",
        "setup",
        "demo_repository",
        "daemon_start",
        "repository_index",
        "quickstart",
        "deterministic_task",
        "managed_tool_approval",
        "final_report",
        "offline_replay",
        "support_bundle",
        "benchmark_smoke",
        "daemon_stop",
        "cleanup",
        "leak_check",
        "uninstall",
    )


def run_clean_install_acceptance(
    kind: AcceptanceKind | str = AcceptanceKind.PRODUCT,
    *,
    root: str | Path = ".",
    temp_parent: str | Path | None = None,
) -> CleanInstallAcceptanceReport:
    selected = AcceptanceKind(kind)
    started = time.monotonic()
    steps: list[AcceptanceStep] = []
    runner: _CleanInstallRunner | None = None
    error: str | None = None
    try:
        repository = _repository_root(Path(root).expanduser().resolve())
        parent = _acceptance_temp_parent(temp_parent)
        with tempfile.TemporaryDirectory(
            prefix=_TEMP_PREFIX,
            dir=str(parent) if parent is not None else None,
        ) as temporary:
            runner = _CleanInstallRunner(
                selected,
                repository=repository,
                temporary_root=Path(temporary).resolve(),
                steps=steps,
            )
            try:
                runner.run()
            except Exception:
                runner.stop_daemon_after_failure()
                raise
    except Exception as exc:
        error = _safe_detail(exc)
    return CleanInstallAcceptanceReport(
        kind=selected,
        ok=error is None,
        version=__version__,
        duration_seconds=time.monotonic() - started,
        steps=tuple(steps),
        error=error,
    )


def run_repeated_clean_install_acceptance(
    repetitions: int,
    kind: AcceptanceKind | str = AcceptanceKind.PRODUCT,
    *,
    root: str | Path = ".",
    temp_parent: str | Path | None = None,
) -> RepeatedCleanInstallAcceptanceReport:
    if (
        isinstance(repetitions, bool)
        or not isinstance(repetitions, int)
        or repetitions < 1
        or repetitions > MAX_CLEAN_INSTALL_REPETITIONS
    ):
        raise ValueError(
            "Clean-install repetitions must be between 1 and "
            f"{MAX_CLEAN_INSTALL_REPETITIONS}."
        )
    selected = AcceptanceKind(kind)
    started = time.monotonic()
    reports: list[CleanInstallAcceptanceReport] = []
    leak_iterations: list[int] = []
    parent = _acceptance_temp_parent(temp_parent)
    with tempfile.TemporaryDirectory(
        prefix=_REPEAT_TEMP_PREFIX,
        dir=str(parent) if parent is not None else None,
    ) as suite_temporary:
        suite_root = Path(suite_temporary).resolve()
        for iteration in range(1, repetitions + 1):
            report = run_clean_install_acceptance(
                selected,
                root=root,
                temp_parent=suite_root,
            )
            reports.append(report)
            if any(suite_root.iterdir()):
                leak_iterations.append(iteration)
                break
            if not report.ok:
                break
    return RepeatedCleanInstallAcceptanceReport(
        kind=selected,
        requested_repetitions=repetitions,
        reports=tuple(reports),
        duration_seconds=time.monotonic() - started,
        state_leak_iterations=tuple(leak_iterations),
    )


class _CleanInstallRunner:
    def __init__(
        self,
        kind: AcceptanceKind,
        *,
        repository: Path,
        temporary_root: Path,
        steps: list[AcceptanceStep],
    ) -> None:
        self.kind = kind
        self.repository = repository
        self.root = temporary_root
        self.steps = steps
        self.private_marker = secrets.token_urlsafe(32)
        self.environment = _offline_environment(
            temporary_root,
            private_marker=self.private_marker,
        )
        self.distributions = temporary_root / "distributions"
        self.environment_root = temporary_root / "venv"
        self.workspace = temporary_root / "workspace"
        self.demo = temporary_root / "demo-python"
        self.product_state = temporary_root / "product-state"
        self.config_file = self.product_state / "config.toml"
        self.registry = temporary_root / "daemon-registry.json"
        self.wheel: Path | None = None
        self.artifacts: tuple[Path, ...] = ()
        self.python: Path | None = None
        self.syndra: Path | None = None
        self.daemon_id: str | None = None
        self.daemon_pid: int | None = None
        self.daemon_pids: set[int] = set()
        self.run_id: str | None = None
        self.reliability_payload: dict[str, Any] | None = None
        self.security_scorecard: Any | None = None
        self.root.joinpath(_OWNER_FILE).write_text(
            json.dumps({"owner": "syndra", "kind": kind.value}) + "\n",
            encoding="utf-8",
        )

    def run(self) -> None:
        actions: dict[str, Callable[[], str]] = {
            "package_build": self._build_package,
            "package_audit": self._audit_package,
            "fresh_environment": self._create_environment,
            "wheel_install": self._install_wheel,
            "installed_origin": self._verify_installed_origin,
            "version": self._version,
            "doctor": self._doctor,
            "setup": self._setup,
            "demo_repository": self._create_demo,
            "daemon_start": self._start_daemon,
            "repository_index": self._build_index,
            "quickstart": self._quickstart,
            "deterministic_task": self._run_task,
            "managed_tool_approval": self._managed_tool_approval,
            "final_report": self._show_report,
            "offline_replay": self._replay,
            "support_bundle": self._support_bundle,
            "benchmark_smoke": self._benchmark_smoke,
            "daemon_stop": self._stop_daemon,
            "cleanup": self._cleanup,
            "leak_check": self._leak_check,
            "uninstall": self._uninstall,
            "clean_install": self._clean_install,
            "migration_verification": self._migration_verification,
            "deterministic_quickstart": self._quickstart,
            "managed_tool_workflow": self._managed_tool_workflow,
            "scoped_approval": self._managed_tool_approval,
            "cancellation": self._cancellation,
            "daemon_restart": self._restart_daemon,
            "trace_integrity": self._trace_integrity,
            "hostile_mcp": self._hostile_mcp,
            "adversarial_path": self._adversarial_path,
            "support_bundle_privacy": self._support_bundle_privacy,
            "reliability_smoke": self._reliability_smoke,
            "performance_smoke": self._performance_smoke,
            "process_worktree_leak_check": self._post_uninstall_leak_check,
        }
        if self.kind == AcceptanceKind.RC:
            actions["doctor"] = self._rc_doctor
            actions["cleanup"] = self._rc_cleanup
        for name in acceptance_step_names(self.kind):
            self._step(name, actions[name])

    def stop_daemon_after_failure(self) -> None:
        if self.daemon_id is None:
            return
        try:
            self._stop_daemon()
        except Exception:
            from agentbus.product.daemon import stop_daemon

            stop_daemon(
                registry_path=self.registry,
                daemon_id=self.daemon_id,
            )
            self.daemon_id = None

    def _step(self, name: str, action: Callable[[], str]) -> None:
        started = time.monotonic()
        try:
            detail = action()
        except Exception as exc:
            self.steps.append(
                AcceptanceStep(
                    name=name,
                    status="failed",
                    detail=_safe_detail(exc),
                    duration_seconds=time.monotonic() - started,
                )
            )
            raise
        self.steps.append(
            AcceptanceStep(
                name=name,
                status="passed",
                detail=detail,
                duration_seconds=time.monotonic() - started,
            )
        )

    def _build_package(self) -> str:
        self.distributions.mkdir()
        arguments = [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--outdir",
            str(self.distributions),
        ]
        if self.kind == AcceptanceKind.PRODUCT:
            arguments.insert(4, "--wheel")
        self._command(arguments, cwd=self.repository, timeout=600)
        wheels = tuple(self.distributions.glob("syndra-*.whl"))
        if len(wheels) != 1:
            raise RuntimeError("Package build did not produce exactly one wheel.")
        self.wheel = wheels[0].resolve(strict=True)
        self.artifacts = tuple(sorted(path.resolve() for path in self.distributions.iterdir()))
        expected = 1 if self.kind == AcceptanceKind.PRODUCT else 2
        if len(self.artifacts) != expected:
            raise RuntimeError("Package build produced an unexpected artifact set.")
        return (
            "Built one local wheel without publishing."
            if self.kind == AcceptanceKind.PRODUCT
            else "Built one local wheel and source distribution without publishing."
        )

    def _audit_package(self) -> str:
        report = audit_distributions(self.artifacts, root=self.repository)
        if not report.ok or {item.kind for item in report.artifacts} != {"wheel", "sdist"}:
            codes = ", ".join(sorted({item.code for item in report.findings})[:10])
            raise RuntimeError("Distribution audit failed" + (f": {codes}" if codes else "."))
        return "Audited wheel and source distribution contents, metadata, and secrets."

    def _create_environment(self) -> str:
        venv.EnvBuilder(with_pip=True).create(self.environment_root)
        self.python = _venv_executable(self.environment_root, "python")
        self.syndra = _venv_executable(self.environment_root, "syndra")
        dependency_paths = _host_dependency_paths()
        if not dependency_paths:
            raise RuntimeError("Offline host dependencies are unavailable.")
        bridge = _venv_site_packages(self.environment_root) / "syndra-host-dependencies.pth"
        bridge.write_text(
            "".join(f"{path}\n" for path in dependency_paths),
            encoding="utf-8",
            newline="\n",
        )
        return "Created an isolated virtual environment with an offline dependency bridge."

    def _install_wheel(self) -> str:
        python = self._required(self.python, "fresh Python")
        wheel = self._required(self.wheel, "wheel")
        requirement = str(wheel) + "[" + ",".join(_PRODUCT_EXTRAS) + "]"
        arguments = install_arguments(python, requirement)
        self._command(arguments, cwd=self.root, timeout=300)
        return "Installed the wheel with IDE and MCP extras; no editable install was used."

    def _verify_installed_origin(self) -> str:
        python = self._required(self.python, "fresh Python")
        payload = self._json_command(
            [
                str(python),
                "-m",
                "syndra.product_acceptance",
                "--verify-install",
                str(self.environment_root),
            ],
            cwd=self.root,
        )
        if not payload.get("ok") or payload.get("version") != __version__:
            raise RuntimeError("Fresh Python did not import the expected Syndra wheel.")
        if payload.get("legacy_import_compatible") is not True:
            raise RuntimeError("The legacy AgentBus import compatibility surface is missing.")
        return "Verified Syndra and legacy AgentBus imports from fresh-environment site-packages."

    def _clean_install(self) -> str:
        self._create_environment()
        self._install_wheel()
        self._verify_installed_origin()
        _create_repository(self.workspace, self.root / "empty-hooks")
        return (
            "Created a fresh environment, installed the wheel with offline "
            "dependencies, and verified its isolated import origin."
        )

    def _migration_verification(self) -> str:
        payload = self._agentbus_json(
            "migrate",
            "verify",
            "--workspace",
            str(self.workspace),
            "--json",
        )
        targets = payload.get("targets")
        if (
            payload.get("ok") is not True
            or payload.get("operation") != "verify"
            or not isinstance(targets, list)
            or len(targets) != 2
            or payload.get("network_used") is not False
        ):
            raise RuntimeError("Fresh-install migration verification was incomplete.")
        return "Verified execution and index migration targets without network access."

    def _version(self) -> str:
        payload = self._agentbus_json("version", "--json")
        if payload.get("version") != __version__:
            raise RuntimeError("Installed version metadata does not match the built wheel.")
        return f"Verified Syndra {__version__} compatibility metadata."

    def _doctor(self) -> str:
        payload = self._agentbus_json(
            "doctor",
            "--workspace",
            str(self.root),
            "--provider",
            "deterministic",
            "--registry-path",
            str(self.registry),
            "--json",
            allowed_returncodes={0, 1},
        )
        if payload.get("network_used") is not False:
            raise RuntimeError("Doctor did not prove its offline execution mode.")
        return "Ran pre-setup product diagnostics without a live provider request."

    def _rc_doctor(self) -> str:
        payload = self._agentbus_json(
            "doctor",
            "--config",
            str(self.config_file),
            "--workspace",
            str(self.workspace),
            "--provider",
            "deterministic",
            "--registry-path",
            str(self.registry),
            "--json",
            allowed_returncodes={0, 1},
        )
        if payload.get("network_used") is not False:
            raise RuntimeError("RC doctor did not prove its offline execution mode.")
        return "Ran post-setup diagnostics against the configured local workspace."

    def _setup(self) -> str:
        if not self.workspace.exists():
            _create_repository(self.workspace, self.root / "empty-hooks")
        payload = self._agentbus_json(
            "setup",
            "--workspace",
            str(self.workspace),
            "--provider",
            "deterministic",
            "--scope",
            "user",
            "--root",
            str(self.product_state),
            "--non-interactive",
            "--cleanup-worktrees",
            "--json",
        )
        if not payload.get("ok") or payload.get("credentials_written") is not False:
            raise RuntimeError("Noninteractive setup did not meet its safe output contract.")
        if Path(payload["config_file"]).resolve() != self.config_file.resolve():
            raise RuntimeError("Setup wrote configuration outside the acceptance state root.")
        return "Configured deterministic execution and local state noninteractively."

    def _create_demo(self) -> str:
        created = self._agentbus_json(
            "demo",
            "create",
            "python",
            "--output",
            str(self.demo),
            "--json",
        )
        preflight = self._agentbus_json(
            "demo",
            "run",
            "python",
            "--workspace",
            str(self.demo),
            "--json",
        )
        if created.get("language") != "python" or preflight.get("ready") is not True:
            raise RuntimeError("The generated Python demo did not expose its expected task.")
        return "Generated and preflighted the intentionally failing Python demo."

    def _start_daemon(self) -> str:
        payload = self._agentbus_json(
            "daemon",
            "--registry-path",
            str(self.registry),
            "--json",
            "start",
            "--config",
            str(self.config_file),
            "--workspace",
            str(self.workspace),
            "--idle-timeout",
            "300",
        )
        daemon = payload.get("daemon", {})
        if daemon.get("lifecycle") != "active" or not daemon.get("process_matches"):
            raise RuntimeError("The fresh-install daemon did not prove process ownership.")
        self.daemon_id = str(daemon["daemon_id"])
        self.daemon_pid = int(daemon["pid"])
        self.daemon_pids.add(self.daemon_pid)
        status = self._agentbus_json(
            "daemon",
            "--registry-path",
            str(self.registry),
            "--json",
            "status",
        )
        if status.get("count") != 1:
            raise RuntimeError("Daemon status did not report exactly one owned daemon.")
        return "Started one authenticated loopback daemon and verified its identity."

    def _build_index(self) -> str:
        payload = self._agentbus_json(
            "index",
            "build",
            "--config",
            str(self.config_file),
            "--workspace",
            str(self.workspace),
            "--json",
        )
        if payload.get("provider_calls") != 0 or payload.get("network_calls") != 0:
            raise RuntimeError("Repository indexing did not remain providerless.")
        return "Built the repository index with zero provider and network calls."

    def _quickstart(self) -> str:
        payload = self._agentbus_json("quickstart", "--json", timeout=180)
        if not payload.get("ok") or not payload.get("cleaned"):
            raise RuntimeError("Deterministic quickstart failed or retained temporary state.")
        if not payload.get("reviewer_approved") or not payload.get("verifier_passed"):
            raise RuntimeError("Quickstart verification or final review did not pass.")
        if sorted(payload.get("changed_files", [])) != [
            "syndra_result.py",
            "test_syndra_result.py",
        ]:
            raise RuntimeError("Quickstart changed-file evidence was incomplete.")
        return "Completed the reviewed deterministic first-task workflow and cleanup."

    def _run_task(self) -> str:
        output = self._agentbus_text(
            "run",
            "--config",
            str(self.config_file),
            "--workflow",
            "multi",
            "--provider",
            "deterministic",
            "--workspace",
            str(self.workspace),
            "--durable",
            "Create and verify the deterministic Syndra calculator.",
            timeout=300,
        )
        match = re.search(r"^Run ID:\s+(\S+)$", output, flags=re.MULTILINE)
        if match is None or "Status: succeeded" not in output:
            raise RuntimeError("The durable deterministic task did not succeed.")
        self.run_id = match.group(1)
        return "Executed a durable deterministic implementation through final review."

    def _show_report(self) -> str:
        run_id = self._required(self.run_id, "durable run ID")
        output = self._agentbus_text(
            "show-run",
            str(run_id),
            "--config",
            str(self.config_file),
        )
        required = (
            "Status: succeeded",
            "Final reviewer: approved",
            "syndra_result.py",
            "test_syndra_result.py",
        )
        hint = f"syndra show-run {run_id} --details"
        if not all(value in output for value in (*required, "Relevant changes", hint)):
            raise RuntimeError("The durable final report omitted required task evidence.")
        details = self._agentbus_text(
            "show-run", str(run_id), "--config", str(self.config_file), "--details"
        )
        if not all(value in details for value in (*required, "Full file inventory", "commit-eligible")):
            raise RuntimeError("The detailed report omitted classified file evidence.")
        return "Inspected the persisted Syndra report, review, and scoped file evidence."

    def _managed_tool_approval(self) -> str:
        python = self._required(self.python, "fresh Python")
        payload = self._json_command(
            [
                str(python),
                "-m",
                "agentbus.product.acceptance_probe",
                "--root",
                str(self.root / "managed-tool-probe"),
            ],
            cwd=self.root,
        )
        required = {
            "ok": True,
            "tool_name": "filesystem.delete",
            "approval_requested": True,
            "approval_approved": True,
            "tool_status": "succeeded",
            "target_deleted": True,
            "provider_calls": 0,
            "network_used": False,
        }
        if any(payload.get(key) != value for key, value in required.items()):
            raise RuntimeError("Managed tool approval probe omitted required evidence.")
        if payload.get("invocation_count") != 1 or payload.get("audit_count", 0) < 1:
            raise RuntimeError("Managed tool approval audit evidence was incomplete.")
        return "Approved and resumed one exact managed filesystem tool invocation."

    def _managed_tool_workflow(self) -> str:
        python = self._required(self.python, "fresh Python")
        payload = self._json_command(
            [
                str(python),
                "-m",
                "agentbus.product.acceptance_probe",
                "--mode",
                "workflow",
                "--root",
                str(self.root / "managed-workflow-probe"),
            ],
            cwd=self.root,
        )
        if (
            payload.get("ok") is not True
            or payload.get("tool_names")
            != ["filesystem.read", "filesystem.write", "test.execute"]
            or payload.get("provider_calls") != 0
            or payload.get("network_used") is not False
        ):
            raise RuntimeError("Managed tool workflow probe omitted required evidence.")
        self._start_daemon()
        self._run_task()
        self._show_report()
        return (
            "Executed read, write, and test tools through the installed managed "
            "runtime and completed a reviewed durable task."
        )

    def _reliability_lifecycle(self) -> dict[str, Any]:
        if self.reliability_payload is None:
            self.reliability_payload = self._agentbus_json(
                "validate",
                "reliability",
                "--runs",
                "2",
                "--parallelism",
                "1",
                "--repository-files",
                "20",
                "--json",
                timeout=300,
            )
        return self.reliability_payload

    def _cancellation(self) -> str:
        payload = self._reliability_lifecycle()
        evidence = payload.get("cancellation_results")
        if (
            payload.get("ok") is not True
            or not isinstance(evidence, dict)
            or int(evidence.get("attempted", 0)) < 1
            or evidence.get("attempted") != evidence.get("passed")
        ):
            raise RuntimeError("Reliability lifecycle cancellation did not pass.")
        return "Cancelled a deterministic lifecycle run and completed its cleanup."

    def _restart_daemon(self) -> str:
        daemon_id = self._required(self.daemon_id, "daemon ID")
        previous_pid = self._required(self.daemon_pid, "daemon PID")
        payload = self._agentbus_json(
            "daemon",
            "--registry-path",
            str(self.registry),
            "--json",
            "restart",
            str(daemon_id),
            "--config",
            str(self.config_file),
            "--workspace",
            str(self.workspace),
            "--idle-timeout",
            "300",
        )
        daemon = payload.get("daemon")
        if (
            not isinstance(daemon, dict)
            or daemon.get("lifecycle") != "active"
            or daemon.get("process_matches") is not True
        ):
            raise RuntimeError("The owned daemon did not restart into active state.")
        self.daemon_id = str(daemon["daemon_id"])
        self.daemon_pid = int(daemon["pid"])
        self.daemon_pids.add(self.daemon_pid)
        if self.daemon_pid == previous_pid or _process_exists(previous_pid):
            raise RuntimeError("The previous daemon process remained after restart.")
        return "Restarted the exact owned daemon and retired its previous process."

    def _replay(self) -> str:
        run_id = self._required(self.run_id, "durable run ID")
        payload = self._agentbus_json(
            "replay",
            str(run_id),
            "--mode",
            "offline",
            "--config",
            str(self.config_file),
            "--json",
            timeout=180,
        )
        session = payload.get("session", {})
        if not isinstance(session, dict) or session.get("status") != "succeeded":
            raise RuntimeError("Offline replay did not reach a successful terminal state.")
        if session.get("provider_calls") != 0 or session.get("network_calls") != 0:
            raise RuntimeError("Offline replay attempted provider or network access.")
        return "Replayed the persisted run offline with zero provider and network calls."

    def _trace_integrity(self) -> str:
        run_id = self._required(self.run_id, "durable run ID")
        payload = self._agentbus_json(
            "trace",
            "verify",
            str(run_id),
            "--config",
            str(self.config_file),
            "--json",
        )
        if (
            payload.get("valid") is not True
            or int(payload.get("object_count", 0)) < 1
            or len(str(payload.get("provenance_root", ""))) != 64
        ):
            raise RuntimeError("Trace integrity verification omitted sealed evidence.")
        return "Verified sealed trace provenance and content-addressed objects."

    def _security_validation(self) -> Any:
        if self.security_scorecard is None:
            from agentbus.security.validation import run_defensive_security_validation

            self.security_scorecard = run_defensive_security_validation(
                self.repository,
                artifacts=self.artifacts,
            )
        if not self.security_scorecard.ok:
            raise RuntimeError("Controlled local defensive validation failed.")
        return self.security_scorecard

    def _security_boundary(self, boundary_id: str) -> Any:
        scorecard = self._security_validation()
        evidence = next(
            (item for item in scorecard.evidence if item.boundary_id == boundary_id),
            None,
        )
        if evidence is None or not evidence.passed:
            raise RuntimeError(f"Security boundary {boundary_id} did not pass.")
        return evidence

    def _hostile_mcp(self) -> str:
        self._security_boundary("hostile_mcp_peer")
        return "Rejected a synthetic in-memory hostile MCP peer and closed it safely."

    def _adversarial_path(self) -> str:
        self._security_boundary("filesystem_containment")
        self._security_boundary("git_safety")
        return "Rejected adversarial local path and Git forms within disposable roots."

    def _support_bundle(self) -> str:
        output = self.root / "syndra-support.zip"
        payload = self._agentbus_json(
            "support-bundle",
            "--config",
            str(self.config_file),
            "--registry-path",
            str(self.registry),
            "--output",
            str(output),
            "--json",
        )
        if not payload.get("ok") or not output.is_file():
            raise RuntimeError("Sanitized support bundle was not created.")
        if payload.get("source_derived_included") is not False:
            raise RuntimeError("Support bundle included source-derived data without consent.")
        if payload.get("network_used") is not False:
            raise RuntimeError("Support bundle did not remain offline.")
        return "Created a bounded sanitized support bundle without source-derived data."

    def _support_bundle_privacy(self) -> str:
        self._support_bundle()
        output = self.root / "syndra-support.zip"
        marker = self.private_marker.encode("utf-8")
        total = 0
        with zipfile.ZipFile(output) as archive:
            members = archive.infolist()
            if len(members) > 1_000:
                raise RuntimeError("Support bundle member count exceeded its bound.")
            for member in members:
                total += member.file_size
                if total > 32 * 1024 * 1024:
                    raise RuntimeError("Support bundle content exceeded its scan bound.")
                if marker in archive.read(member):
                    raise RuntimeError("A private marker reached the support bundle.")
        self._security_boundary("diagnostic_privacy")
        return "Inspected the bounded support bundle and confirmed diagnostic privacy."

    def _reliability_smoke(self) -> str:
        payload = self._reliability_lifecycle()
        process = payload.get("process_leaks")
        worktree = payload.get("worktree_leaks")
        if (
            payload.get("ok") is not True
            or payload.get("network_used") is not False
            or not isinstance(process, dict)
            or not isinstance(worktree, dict)
            or process.get("count") != 0
            or worktree.get("count") != 0
        ):
            raise RuntimeError("Release reliability smoke reported a leak or failure.")
        return "Passed bounded reliability evidence with no process or worktree leaks."

    def _performance_smoke(self) -> str:
        baseline = self.root / "rc-performance-baseline.json"
        baseline_payload = self._agentbus_json(
            "benchmark",
            "all",
            "--files",
            "20",
            "--iterations",
            "1",
            "--output",
            str(baseline),
            "--json",
            timeout=300,
        )
        current = self._agentbus_json(
            "benchmark",
            "all",
            "--files",
            "20",
            "--iterations",
            "1",
            "--baseline",
            str(baseline),
            "--json",
            timeout=300,
        )
        scorecard = current.get("performance_scorecard")
        if (
            baseline_payload.get("ok") is not True
            or current.get("ok") is not True
            or not isinstance(scorecard, dict)
            or scorecard.get("ok") is not True
            or scorecard.get("regression_count") != 0
            or scorecard.get("compared_metric_count") != 11
            or current.get("network_used") is not False
        ):
            raise RuntimeError("Release performance smoke found unacceptable evidence.")
        return "Compared all 11 release metrics with no broad performance regression."

    def _rc_cleanup(self) -> str:
        self._stop_daemon()
        return self._cleanup()

    def _benchmark_smoke(self) -> str:
        payload = self._agentbus_json(
            "benchmark",
            "startup",
            "--iterations",
            "1",
            "--json",
            timeout=180,
        )
        if payload.get("ok") is not True or payload.get("network_used") is not False:
            raise RuntimeError("Offline startup benchmark did not pass its broad budget.")
        return "Ran the startup benchmark smoke within its broad regression budget."

    def _stop_daemon(self) -> str:
        if self.daemon_id is None:
            return "No daemon required stopping."
        daemon_id = self.daemon_id
        payload = self._agentbus_json(
            "daemon",
            "--registry-path",
            str(self.registry),
            "--json",
            "stop",
            daemon_id,
        )
        if payload.get("stopped") != daemon_id:
            raise RuntimeError("The owned daemon did not acknowledge shutdown.")
        self.daemon_id = None
        return "Stopped the exact registry-bound daemon process."

    def _cleanup(self) -> str:
        payload = self._agentbus_json(
            "cleanup",
            "--config",
            str(self.config_file),
            "--registry-path",
            str(self.registry),
            "--all-runtime-state",
            "--yes",
            "--json",
        )
        if payload.get("ok") is not True:
            raise RuntimeError("Explicit cleanup did not complete safely.")
        return "Removed only validated Syndra-owned runtime state after confirmation."

    def _leak_check(self) -> str:
        registry = self._agentbus_json(
            "daemon",
            "--registry-path",
            str(self.registry),
            "--json",
            "status",
        )
        if registry.get("count") != 0:
            raise RuntimeError("A Syndra daemon registration remained after shutdown.")
        if any(_process_exists(pid) for pid in self.daemon_pids):
            raise RuntimeError("The owned Syndra daemon process remained active.")
        worktrees = self._command(
            ["git", "worktree", "list", "--porcelain"],
            cwd=self.workspace,
        )
        if sum(line.startswith("worktree ") for line in worktrees.splitlines()) != 1:
            raise RuntimeError("A temporary Git worktree remained after acceptance.")
        _assert_private_marker_absent(self.root, self.private_marker)
        return "Verified no daemon, worktree, or persisted credential marker leaked."

    def _uninstall(self) -> str:
        python = self._required(self.python, "fresh Python")
        self._command(
            [
                str(python),
                "-m",
                "pip",
                "uninstall",
                "--yes",
                "syndra",
            ],
            cwd=self.root,
            timeout=180,
        )
        site_packages = _venv_site_packages(self.environment_root)
        local_artifacts = [
            site_packages / "syndra",
            site_packages / "agentbus",
            *site_packages.glob("syndra-*.dist-info"),
        ]
        if any(path.exists() for path in local_artifacts):
            raise RuntimeError("Syndra wheel files remained after uninstall.")
        result = self._command(
            [
                str(python),
                "-I",
                "-c",
                (
                    "import importlib.util; "
                    "names = ('syndra', 'agentbus'); "
                    "print('present' if any(importlib.util.find_spec(name) "
                    "for name in names) else 'absent')"
                ),
            ],
            cwd=self.root,
        )
        if result.strip() != "absent":
            raise RuntimeError("Syndra or its legacy alias remained importable after uninstall.")
        return "Uninstalled the wheel from the fresh virtual environment."

    def _post_uninstall_leak_check(self) -> str:
        from agentbus.control.registry import DaemonRegistry, process_matches

        entries = DaemonRegistry(self.registry).list()
        if entries or any(process_matches(entry) for entry in entries):
            raise RuntimeError("A daemon registration remained after uninstall.")
        if any(_process_exists(pid) for pid in self.daemon_pids):
            raise RuntimeError("An owned daemon process remained after uninstall.")
        worktrees = self._command(
            ["git", "worktree", "list", "--porcelain"],
            cwd=self.workspace,
        )
        if sum(line.startswith("worktree ") for line in worktrees.splitlines()) != 1:
            raise RuntimeError("A temporary Git worktree remained after uninstall.")
        _assert_private_marker_absent(self.root, self.private_marker)
        return "Verified post-uninstall process, worktree, and credential cleanup."

    def _agentbus_json(
        self,
        *arguments: str,
        timeout: float = 120,
        allowed_returncodes: set[int] | None = None,
    ) -> dict[str, Any]:
        output = self._agentbus_text(
            *arguments,
            timeout=timeout,
            allowed_returncodes=allowed_returncodes,
        )
        try:
            payload = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Syndra command did not return valid JSON.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Syndra JSON output must be an object.")
        return payload

    def _agentbus_text(
        self,
        *arguments: str,
        timeout: float = 120,
        allowed_returncodes: set[int] | None = None,
    ) -> str:
        executable = self._required(self.syndra, "Syndra console script")
        return self._command(
            [str(executable), *arguments],
            cwd=self.root,
            timeout=timeout,
            allowed_returncodes=allowed_returncodes,
        )

    def _json_command(
        self,
        arguments: list[str],
        *,
        cwd: Path,
    ) -> dict[str, Any]:
        output = self._command(arguments, cwd=cwd)
        try:
            payload = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Acceptance helper did not return valid JSON.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Acceptance helper JSON must be an object.")
        return payload

    def _command(
        self,
        arguments: list[str],
        *,
        cwd: Path,
        timeout: float = 120,
        allowed_returncodes: set[int] | None = None,
    ) -> str:
        completed = subprocess.run(
            arguments,
            cwd=cwd,
            env=self.environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            check=False,
        )
        allowed = {0} if allowed_returncodes is None else allowed_returncodes
        output = completed.stdout + completed.stderr
        if self.private_marker in output:
            raise RuntimeError("A private acceptance marker reached command output.")
        if completed.returncode not in allowed:
            detail = redact_text(output[-4_000:], max_chars=1_000) or "no safe output"
            raise AcceptanceCommandError(
                f"Command {Path(arguments[0]).name} failed with "
                f"exit code {completed.returncode}: {detail}"
            )
        return completed.stdout.strip()

    @staticmethod
    def _required(value: Any, label: str) -> Any:
        if value is None:
            raise RuntimeError(f"Acceptance {label} is unavailable.")
        return value


def install_arguments(python: Path, requirement: str) -> list[str]:
    return [
        str(python),
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-index",
        "--no-deps",
        requirement,
    ]


def installed_origin_payload(environment_root: str | Path) -> dict[str, Any]:
    import syndra
    import agentbus

    environment = Path(environment_root).expanduser().resolve(strict=True)
    package = Path(syndra.__file__).resolve(strict=True)
    legacy_package = Path(agentbus.__file__).resolve(strict=True)
    site_packages = _venv_site_packages(environment).resolve(strict=True)
    ok = package.is_relative_to(site_packages) and legacy_package.is_relative_to(
        site_packages
    )
    compatible = agentbus.__version__ == syndra.__version__
    return {
        "ok": ok and compatible,
        "version": syndra.__version__,
        "wheel_origin": ok,
        "legacy_import_compatible": compatible,
        "editable_install": False,
        "repository_pythonpath_used": False,
    }


def _create_repository(workspace: Path, hooks: Path) -> None:
    workspace.mkdir()
    hooks.mkdir()
    workspace.joinpath("README.md").write_text(
        "# Syndra clean-install acceptance\n",
        encoding="utf-8",
        newline="\n",
    )
    workspace.joinpath("baseline.py").write_text(
        "VALUE = 1\n",
        encoding="utf-8",
        newline="\n",
    )
    workspace.joinpath("test_baseline.py").write_text(
        "import unittest\n\n\n"
        "class BaselineTest(unittest.TestCase):\n"
        "    def test_baseline(self):\n"
        "        self.assertEqual(1, 1)\n",
        encoding="utf-8",
        newline="\n",
    )
    _local_git(workspace, "init", "-q", "--initial-branch=main")
    _local_git(workspace, "add", "--all")
    _local_git(
        workspace,
        "-c",
        f"core.hooksPath={hooks}",
        "-c",
        "commit.gpgSign=false",
        "-c",
        "user.name=Syndra Acceptance",
        "-c",
        "user.email=acceptance@syndra.invalid",
        "commit",
        "-q",
        "-m",
        "test: initialize clean-install repository",
    )


def _local_git(workspace: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=workspace,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError("Local acceptance Git operation failed.")
    return completed.stdout.strip()


def _repository_root(root: Path) -> Path:
    completed = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
        check=False,
    )
    if completed.returncode != 0:
        raise ValueError("Product acceptance root must be a Git repository.")
    discovered = Path(completed.stdout.strip()).resolve()
    if os.path.normcase(str(discovered)) != os.path.normcase(str(root)):
        raise ValueError("Product acceptance root must equal the Git top-level directory.")
    return discovered


def _acceptance_temp_parent(value: str | Path | None) -> Path | None:
    if value is None:
        return None
    parent = Path(value).expanduser().resolve(strict=True)
    if not parent.is_dir():
        raise ValueError("Acceptance temporary parent must be a directory.")
    return parent


def _offline_environment(
    root: Path,
    *,
    private_marker: str | None = None,
) -> dict[str, str]:
    blocked = ("CREDENTIAL", "KEY", "PASSWORD", "SECRET", "TOKEN")
    environment = {
        key: value
        for key, value in os.environ.items()
        if not any(marker in key.upper() for marker in blocked)
        and key.upper() != "PYTHONPATH"
        and not key.upper().startswith("GIT_CONFIG_")
    }
    home = root / "home"
    appdata = root / "appdata"
    local_appdata = root / "local-appdata"
    temporary = root / "temporary"
    for directory in (home, appdata, local_appdata, temporary):
        directory.mkdir(exist_ok=True)
    environment.update(
        {
            "SYNDRA_PROVIDER": "deterministic",
            "SYNDRA_STATE_DIR": str(root / ".syndra"),
            "SYNDRA_RUNS_DIR": str(root / ".syndra" / "runs"),
            "SYNDRA_MODEL_MAX_RETRIES": "0",
            "SYNDRA_KEEP_WORKTREES": "false",
            "SYNDRA_ACCEPTANCE": "1",
            "AZURE_OPENAI_ENDPOINT": "https://acceptance.invalid",
            "AZURE_OPENAI_API_KEY": private_marker or secrets.token_urlsafe(32),
            "AZURE_OPENAI_DEFAULT_DEPLOYMENT": "acceptance-only",
            "ALL_PROXY": "http://127.0.0.1:9",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONSAFEPATH": "1",
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(appdata),
            "LOCALAPPDATA": str(local_appdata),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "TMPDIR": str(temporary),
        }
    )
    return environment


def _host_dependency_paths() -> tuple[Path, ...]:
    paths: list[Path] = []
    for value in (*site.getsitepackages(), *sys.path):
        if not value:
            continue
        path = Path(value).expanduser().resolve()
        if path.is_dir() and (path / "pydantic").is_dir() and path not in paths:
            paths.append(path)
    return tuple(paths)


def _venv_executable(environment: Path, name: str) -> Path:
    if os.name == "nt":
        return environment / "Scripts" / f"{name}.exe"
    return environment / "bin" / name


def _venv_site_packages(environment: Path) -> Path:
    if os.name == "nt":
        return environment / "Lib" / "site-packages"
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    return environment / "lib" / version / "site-packages"


def _assert_private_marker_absent(root: Path, private_marker: str) -> None:
    marker = private_marker.encode("utf-8")
    inspected = 0
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        inspected += 1
        if inspected > 100_000:
            raise RuntimeError("Acceptance credential scan exceeded its file bound.")
        try:
            size = path.stat().st_size
            if size > 32 * 1024 * 1024:
                continue
            if marker in path.read_bytes():
                raise RuntimeError("A private acceptance marker was persisted to disk.")
        except PermissionError as exc:
            raise RuntimeError("Acceptance credential scan could not read a file.") from exc


def _process_exists(pid: int) -> bool:
    return process_is_running(pid)


def _safe_detail(error: BaseException) -> str:
    detail = redact_text(str(error), max_chars=1_000)
    return detail or type(error).__name__
