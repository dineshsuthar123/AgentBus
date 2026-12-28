"""Run bounded built-in workflows for an explicit list of enterprise tenants."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import threading
import time
import uuid

import psycopg
from fastapi import HTTPException
from opentelemetry import trace
from opentelemetry.trace import SpanKind

from ..actions import ActionService
from ..auth import IDENTIFIER_PATTERN
from ..db import TENANT_PATTERN, Database
from ..effects import load_effect_connectors
from ..model_broker import load_model_providers
from ..model_broker.store import ModelBroker
from ..telemetry import (
    configure_telemetry,
    load_claim_timing,
    measure_phase,
    record_queue_age,
    trace_context,
)
from .model_steps import load_model_prompts, model_workflows_enabled
from .models import digest
from .notifications import workflow_notifications
from .store import RuntimeStore
from .workflow_models import (
    COUNTER_HANDLER,
    DEFAULT_POOL,
    DIGEST_HANDLERS,
    MODEL_HANDLER,
    MODEL_POOL,
    VERIFIED_EFFECT_HANDLER,
)

logger = logging.getLogger(__name__)
tracer = trace.get_tracer("syndra.enterprise.runtime")


def work_once(
    runtime: RuntimeStore, tenant_id: str, worker_id: str, lease_seconds: int, *, pool: str = DEFAULT_POOL,
    actions: ActionService | None = None, model_broker: ModelBroker | None = None,
    model_prompts: dict[tuple[str, str], str] | None = None,
) -> bool:
    supported_kinds = (*DIGEST_HANDLERS, COUNTER_HANDLER)
    if pool == "verified-effects" and actions is not None and actions.effect_connectors:
        supported_kinds = (*supported_kinds, VERIFIED_EFFECT_HANDLER)
    if pool == MODEL_POOL and model_broker is not None and model_prompts:
        supported_kinds = (*supported_kinds, MODEL_HANDLER)
    with load_claim_timing(tenant_id) as timing, measure_phase("workflow.claim"):
        claim = runtime.claim(tenant_id, worker_id, lease_seconds, pool=pool, supported_kinds=supported_kinds)
        if timing is not None:
            timing["claimed"] = claim is not None
            if claim is not None:
                timing["queue_age_ms"] = round(claim.queue_age * 1000, 3)
    if claim is None:
        return False
    carrier = {"traceparent": claim.traceparent} if claim.traceparent else {}
    with tracer.start_as_current_span(
        "syndra.runtime.execute", context=trace_context.extract(carrier), kind=SpanKind.CONSUMER,
    ) as span:
        span.set_attribute("syndra.runtime.kind", claim.kind)
        span.set_attribute("syndra.runtime.queue_age_seconds", claim.queue_age)
        record_queue_age(claim.kind, claim.queue_age)
        if claim.workflow_run_id is not None and claim.workflow_step is not None:
            span.set_attribute("syndra.runtime.workflow.id", claim.workflow_run_id)
            span.set_attribute("syndra.runtime.workflow.step", claim.workflow_step)
        if claim.kind == COUNTER_HANDLER:
            actions = actions or ActionService(runtime.db)
            dispatched = runtime.apply_counter_job(claim, actions)
            if dispatched is not None:
                action_id, resource, form, applied = dispatched
                action = actions._observe_counter(tenant_id, action_id, resource, form, applied=applied)
                result, error, known = runtime.counter_result(action)
                runtime.finish(claim, result, error_code=error, observed=known)
            return True
        if claim.kind == VERIFIED_EFFECT_HANDLER and actions is not None:
            prepared = runtime.prepare_verified_job(claim, actions)
            if prepared is not None:
                probe, principal = prepared
                try:
                    actions.execute_prepared_effect(
                        probe, principal, workflow_guard=lambda conn: runtime.permits_verified_dispatch(conn, claim),
                    )
                except HTTPException:
                    # The outbox independently decides whether a dispatch marker was consumed.
                    pass
                runtime.finish_verified_job(claim)
            return True
        if claim.kind == MODEL_HANDLER and model_broker is not None and model_prompts:
            prepared = runtime.prepare_model_job(claim, model_broker, model_prompts)
            if prepared is not None:
                result = asyncio.run(prepared.call(model_broker))
                runtime.finish_model_job(claim, model_broker, prepared, result)
            return True
        if claim.kind not in DIGEST_HANDLERS:
            runtime.finish(claim, error_code="UNSUPPORTED_WORKFLOW")
            return True

        observed = digest(claim.payload["document"])
        expected = claim.payload["expected_sha256"]
        matches = observed == expected
        runtime.finish(
            claim,
            {"observed_sha256": observed, "expected_sha256": expected, "match": matches},
            error_code=None if matches else "POSTCONDITION_MISMATCH",
        )
        span.set_attribute("syndra.runtime.verified", matches)
    return True


def _run_worker(
    tenants: tuple[str, ...], runtime: RuntimeStore, actions: ActionService, worker_id: str, pool: str,
    stop: threading.Event, wake: threading.Event, *, model_broker: ModelBroker | None = None,
    model_prompts: dict[tuple[str, str], str] | None = None,
) -> None:
    """Give each eligible tenant one visit per sweep, including outbox reconciliation."""
    next_registration = dict.fromkeys(tenants, 0.0)
    cooldown: dict[str, float] = {}
    while not stop.is_set():
        processed = False
        for tenant_id in tenants:
            if stop.is_set():
                return
            now = time.monotonic()
            if tenant_id in cooldown:
                if now < cooldown[tenant_id]:
                    continue
                del cooldown[tenant_id]
            try:
                if now >= next_registration[tenant_id]:
                    runtime.register_worker(tenant_id, worker_id, pool)
                    next_registration[tenant_id] = now + 10
                processed = actions.reconcile_due(tenant_id) or processed
                processed = work_once(
                    runtime, tenant_id, worker_id, lease_seconds=30, pool=pool, actions=actions,
                    model_broker=model_broker, model_prompts=model_prompts,
                ) or processed
            except psycopg.Error as exc:
                # Never log a DSN, tenant identifier or payload from the exception.
                logger.warning("Worker database operation unavailable (%s).", type(exc).__name__)
                if isinstance(exc, psycopg.errors.LockNotAvailable):
                    # Defer this tenant after a lock timeout. Never retry a dispatch here.
                    cooldown[tenant_id] = time.monotonic() + 2
                    continue
                # Connection loss, quarantine and uncertain commit remain sweep-wide barriers.
                stop.wait(2)
                break
        else:
            if len(cooldown) == len(tenants):
                # Notifications cannot make a cooling tenant eligible. Shutdown still can interrupt.
                stop.wait(max(0.0, min(cooldown.values()) - time.monotonic()))
            elif not processed:
                wake.wait(0.5)
                wake.clear()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    tenants = tuple(dict.fromkeys(filter(None, (
        value.strip() for value in os.environ.get("SYNDRA_ENTERPRISE_WORKER_TENANTS", "").split(",")
    ))))
    if not tenants or len(tenants) > 100 or any(
        re.fullmatch(TENANT_PATTERN, tenant) is None for tenant in tenants
    ):
        logger.error("Configure 1-100 tenant IDs in SYNDRA_ENTERPRISE_WORKER_TENANTS.")
        return 2
    dsn = os.environ.get("SYNDRA_ENTERPRISE_DSN")
    if not dsn:
        logger.error("Configure SYNDRA_ENTERPRISE_DSN.")
        return 2
    pool = os.environ.get("SYNDRA_ENTERPRISE_WORKER_POOL", DEFAULT_POOL)
    if re.fullmatch(IDENTIFIER_PATTERN, pool) is None:
        logger.error("Configure a valid SYNDRA_ENTERPRISE_WORKER_POOL identifier.")
        return 2
    db = Database(dsn, max_size=2)
    runtime = RuntimeStore(db)
    actions = ActionService(db, effect_connectors=load_effect_connectors(
        os.getenv("SYNDRA_ENTERPRISE_EFFECT_CONNECTORS"),
        preview=os.getenv("SYNDRA_ENTERPRISE_PREVIEW") == "1",
    ))
    model_broker = None
    model_prompts = None
    if pool == MODEL_POOL and model_workflows_enabled():
        try:
            providers = load_model_providers(
                os.getenv("SYNDRA_ENTERPRISE_MODEL_PROVIDERS"),
                preview=os.getenv("SYNDRA_ENTERPRISE_PREVIEW") == "1",
            )
            model_prompts = load_model_prompts(os.environ["SYNDRA_ENTERPRISE_WORKER_MODEL_PROMPTS_FILE"])
            if not providers:
                raise ValueError("No model bindings")
        except (ValueError, OSError, KeyError):
            logger.error("Model reservation workers require readable provider and private prompt catalogs.")
            return 2
        model_broker = ModelBroker(db, providers)
    configure_telemetry(service_name="syndra-enterprise-worker")
    worker_id = f"worker-{uuid.uuid4().hex}"
    stop = threading.Event()
    wake = threading.Event()

    def request_stop(*_) -> None:
        stop.set()
        wake.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        db.open()
        db.check()
        logger.info("Worker ready in pool %s for %d configured tenants.", pool, len(tenants))
        with workflow_notifications(dsn, wake, enabled=os.getenv("SYNDRA_ENTERPRISE_WORKER_WAKE") == "1"):
            _run_worker(
                tenants, runtime, actions, worker_id, pool, stop, wake,
                model_broker=model_broker, model_prompts=model_prompts,
            )
    finally:
        db.close()
    logger.info("Worker stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
