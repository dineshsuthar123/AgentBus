from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Query, Request
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from starlette.concurrency import run_in_threadpool

from ..auth import Principal, require_principal
from ..models import Identifier
from .models import (
    LOCAL_DISPATCH_DEADLINE, PROVIDER_TIMEOUT, BudgetInput, ModelBudgetView, ModelCatalogView, ModelDispatchView,
    ModelPolicyInput, ModelPolicyView, ModelRequestsView, ModelRequestView,
    PromptInput, ReconcileInput, RequestState, ReserveInput,
)
from .providers import Provider, ProviderBindings, ProviderResult, generate, load_model_providers
from .store import ModelBroker

Actor = Annotated[Principal, Depends(require_principal)]

__all__ = ["create_model_broker_router", "load_model_providers"]


async def _wait_for_cancellation(broker: ModelBroker, tenant_id: str, request_id: str) -> None:
    while True:
        await asyncio.sleep(0.5)
        if await run_in_threadpool(broker.cancellation_requested, tenant_id, request_id):
            return


async def _execute(
    broker: ModelBroker, transport: httpx.AsyncClient, tenant_id: str, row: dict,
    provider: Provider, prompt: str,
) -> ProviderResult:
    remaining = (row["dispatch_deadline"] - datetime.now(timezone.utc)).total_seconds()
    if remaining <= PROVIDER_TIMEOUT + 2:
        return ProviderResult(LOCAL_DISPATCH_DEADLINE)
    call = asyncio.create_task(generate(transport, provider, prompt, row["output_token_ceiling"]))
    cancel = asyncio.create_task(_wait_for_cancellation(broker, tenant_id, row["id"]))
    try:
        finished, _ = await asyncio.wait((call, cancel), return_when=asyncio.FIRST_COMPLETED)
        if call in finished:
            return call.result()
        try:
            cancel.result()
        except (DatabaseError, PoolTimeout):
            return ProviderResult("cancellation_status_unavailable")
        return ProviderResult("local_wait_cancelled")
    finally:
        for task in (call, cancel):
            if not task.done():
                task.cancel()
        await asyncio.gather(call, cancel, return_exceptions=True)


def create_model_broker_router(providers: ProviderBindings) -> APIRouter:
    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(PROVIDER_TIMEOUT, connect=3, pool=2),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        ) as transport:
            app.state.model_broker_transport = transport
            yield

    router = APIRouter(prefix="/v1/models", tags=["Model governance"], lifespan=lifespan)

    def broker(request: Request) -> ModelBroker:
        return ModelBroker(request.app.state.db, providers)

    @router.get("/catalog", response_model=ModelCatalogView)
    def model_catalog(request: Request, actor: Actor):
        return broker(request).catalog(actor)

    @router.put("/policies/{model_id}", response_model=ModelPolicyView)
    def publish_model_policy(model_id: Identifier, form: ModelPolicyInput, request: Request, actor: Actor):
        return broker(request).write_policy(actor, model_id, form)

    @router.get("/budget", response_model=ModelBudgetView)
    def model_budget(request: Request, actor: Actor):
        return broker(request).budget(actor)

    @router.put("/budget", response_model=ModelBudgetView)
    def update_model_budget(form: BudgetInput, request: Request, actor: Actor):
        return broker(request).budget(actor, form)

    @router.post("/requests", status_code=201, response_model=ModelRequestView)
    def reserve_model_request(form: ReserveInput, request: Request, actor: Actor):
        return broker(request).reserve(actor, form)

    @router.get("/requests", response_model=ModelRequestsView)
    def list_model_requests(request: Request, actor: Actor, state: RequestState | None = None,
                            limit: Annotated[int, Query(ge=1, le=250)] = 100,
                            offset: Annotated[int, Query(ge=0, le=10_000)] = 0):
        return broker(request).list_requests(actor, state, limit, offset)

    @router.get("/requests/{request_id}", response_model=ModelRequestView)
    def inspect_model_request(request_id: Identifier, request: Request, actor: Actor):
        return broker(request).inspect(actor, request_id)

    @router.post("/requests/{request_id}/dispatch", response_model=ModelDispatchView, response_model_exclude_unset=True)
    async def dispatch_model_request(request_id: Identifier, form: PromptInput, request: Request, actor: Actor):
        service = broker(request)
        row, provider = await run_in_threadpool(service.begin, actor, request_id, form.prompt)
        if provider is None:
            return row
        result = await _execute(service, request.app.state.model_broker_transport, actor.tenant_id, row, provider, form.prompt)
        settled, may_disclose = await run_in_threadpool(service.finish, actor, request_id, result)
        if may_disclose:
            settled["output"] = result.text
        return settled

    @router.post("/requests/{request_id}/cancel", response_model=ModelRequestView)
    def cancel_model_request(request_id: Identifier, request: Request, actor: Actor):
        return broker(request).cancel(actor, request_id)

    @router.post("/requests/{request_id}/reconcile", response_model=ModelRequestView)
    def reconcile_model_request(request_id: Identifier, form: ReconcileInput, request: Request, actor: Actor):
        return broker(request).reconcile(actor, request_id, form)

    return router
