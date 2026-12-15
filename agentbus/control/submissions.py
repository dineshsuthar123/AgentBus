"""Durable local submission bindings. No client-provided identity is authority."""
from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path

from agentbus.config import AgentBusConfig
from agentbus.control.errors import (
    ControlPlaneConflictError,
    ControlPlaneForbiddenError,
)
from agentbus.control.models import RunAcceptedResponse, RunCreateRequest
from agentbus.execution.models import RunRecord
from agentbus.execution.state_store import SubmissionIdentity
from agentbus.tools.protocol import sha256_json

# HTTP supplies a fresh authenticator. Direct Python callers run inside the daemon.
Authorize = Callable[[], str]


def embedded_caller() -> str:
    return "embedded"


def workspace_key(workspace: str | Path) -> str:
    return os.path.normcase(str(Path(workspace).resolve()))


def context_digest(config: AgentBusConfig, database: Path, caller: str) -> str:
    if not caller:
        raise ControlPlaneForbiddenError("An authenticated local caller is required.")
    # One local owner per daemon. Neither its port nor its short-lived credential
    # is a durable user identity. Never accept a principal from request metadata.
    owner: int | str
    if sys.platform == "win32":
        owner = workspace_key(Path.home())
    else:
        owner = os.geteuid()
    return sha256_json([
        "syndra-control-context-v1", owner, caller, workspace_key(database),
        workspace_key(config.workspace_path), config.policy_mode,
        config.tool_resource_budget, config.mcp_server_configs,
    ])


def submission_identity(request: RunCreateRequest, config: AgentBusConfig,
                        context: str) -> SubmissionIdentity:
    if request.submission_key is None:
        raise ControlPlaneConflictError("Submission reconciliation requires a key.")
    # Hash all validated fields including defaults and caller metadata before
    # redaction. Also bind effective server-side routing and execution options.
    options = {
        field.name: getattr(config, field.name) for field in fields(config)
        if field.name not in {
            "azure_openai_api_key", "workspace_dir", "daemon_auto_start",
            "daemon_idle_timeout_seconds", "log_level", "log_retention_files",
            "vscode_default_workflow", "vscode_default_durable", "vscode_default_parallel",
        }
    }
    intent = request.model_dump(mode="json", exclude={"submission_key"})
    intent["workspace"] = workspace_key(request.workspace)
    try:
        digest = sha256_json(["syndra-control-request-v1", intent, options])
    except (TypeError, ValueError) as exc:
        raise ControlPlaneConflictError("Submission intent must be finite JSON.") from exc
    return SubmissionIdentity(
        key_digest=sha256_json(["syndra-control-key-v1", request.submission_key]),
        context_digest=context,
        request_digest=digest,
    )


def accepted(run: RunRecord) -> RunAcceptedResponse:
    return RunAcceptedResponse(
        run_id=run.run_id, status=run.status.value,
        workspace=run.workspace, created_at=run.created_at,
    )
