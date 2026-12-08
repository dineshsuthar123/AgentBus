from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, JsonValue

from ..auth import Principal, require_principal
from .models import JobSubmission, RuntimeSettings
from .store import RuntimeErrorResponse, RuntimeStore

router = APIRouter(prefix="/v1/runtime", tags=["Runtime"])
JobId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]



class Job(BaseModel):
    id: str
    kind: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "uncertain"]
    priority: int
    attempt: int
    fence: int
    available_at: datetime
    created_at: datetime
    updated_at: datetime
    lease_expires_at: datetime | None
    cancel_requested: bool
    result: dict[str, JsonValue] | None
    error_code: str | None
    workflow_run_id: str | None = None


class Attempt(BaseModel):
    attempt: int
    fence: int
    worker_id: str
    status: str
    effect_started: bool
    error_code: str | None
    finished_at: datetime


class JobDetail(Job):
    requester_id: str
    effect_started: bool
    attempts: list[Attempt]


class JobPage(BaseModel):
    items: list[Job]


class Capabilities(BaseModel):
    hosted_execution_available: Literal[False] = False
    hosted_execution_reason: str = "NO_QUALIFIED_ISOLATION_PROVIDER"
    supported_workflows: list[Literal["digest.verify.v1"]]


def runtime_store(request: Request) -> RuntimeStore:
    return RuntimeStore(request.app.state.db)


def translate_error(exc: RuntimeErrorResponse) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.code)


@router.get("/capabilities", response_model=Capabilities)
def capabilities(principal: Annotated[Principal, Depends(require_principal)]):
    return Capabilities(supported_workflows=["digest.verify.v1"])


@router.get("/settings", response_model=RuntimeSettings)
def get_settings(
    principal: Annotated[Principal, Depends(require_principal)],
    runtime: Annotated[RuntimeStore, Depends(runtime_store)],
):
    principal.require("owner", "admin", "operator", "auditor")
    return runtime.settings(principal.tenant_id)


@router.put("/settings", response_model=RuntimeSettings)
def put_settings(
    settings: RuntimeSettings,
    principal: Annotated[Principal, Depends(require_principal)],
    runtime: Annotated[RuntimeStore, Depends(runtime_store)],
):
    principal.require("owner", "admin")
    return runtime.configure(principal, settings)


@router.post("/jobs", response_model=Job, status_code=202)
def submit(
    job: JobSubmission,
    principal: Annotated[Principal, Depends(require_principal)],
    runtime: Annotated[RuntimeStore, Depends(runtime_store)],
):
    principal.require("owner", "admin", "operator", "developer", "service_agent")
    try:
        return runtime.submit(principal, job)
    except RuntimeErrorResponse as exc:
        raise translate_error(exc) from exc


@router.get("/jobs", response_model=JobPage)
def list_jobs(
    principal: Annotated[Principal, Depends(require_principal)],
    runtime: Annotated[RuntimeStore, Depends(runtime_store)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
):
    requester = principal.id if principal.role in {"service_agent", "developer"} else None
    return {"items": runtime.list_jobs(principal.tenant_id, requester, limit, offset)}


@router.get("/jobs/{job_id}", response_model=JobDetail)
def get_job(
    job_id: JobId,
    principal: Annotated[Principal, Depends(require_principal)],
    runtime: Annotated[RuntimeStore, Depends(runtime_store)],
):
    requester = principal.id if principal.role in {"service_agent", "developer"} else None
    try:
        return runtime.get(principal.tenant_id, job_id, requester)
    except RuntimeErrorResponse as exc:
        raise translate_error(exc) from exc


@router.post("/jobs/{job_id}/cancel", response_model=Job)
def cancel(
    job_id: JobId,
    principal: Annotated[Principal, Depends(require_principal)],
    runtime: Annotated[RuntimeStore, Depends(runtime_store)],
):
    principal.require("owner", "admin", "operator", "developer", "service_agent")
    requester = principal.id if principal.role in {"service_agent", "developer"} else None
    try:
        return runtime.cancel(principal, job_id, requester)
    except RuntimeErrorResponse as exc:
        raise translate_error(exc) from exc
