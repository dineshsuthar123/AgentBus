"""Run bounded built-in workflows for an explicit list of enterprise tenants."""

from __future__ import annotations

import logging
import os
import re
import signal
import threading
import time
import uuid

import psycopg
from opentelemetry import trace
from opentelemetry.trace import SpanKind

from ..actions import ActionService
from ..auth import IDENTIFIER_PATTERN
from ..db import Database, TENANT_PATTERN
from ..telemetry import configure_telemetry, measure_phase, record_queue_age, trace_context
from .models import digest
from .store import RuntimeStore
from .workflow_models import COUNTER_HANDLER, DEFAULT_POOL, DIGEST_HANDLERS

logger = logging.getLogger(__name__)
tracer = trace.get_tracer("syndra.enterprise.runtime")


def work_once(
    runtime: RuntimeStore, tenant_id: str, worker_id: str, lease_seconds: int, *, pool: str = DEFAULT_POOL,
) -> bool:
    with measure_phase("workflow.claim"):
        claim = runtime.claim(tenant_id, worker_id, lease_seconds, pool=pool)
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
            actions = ActionService(runtime.db)
            dispatched = runtime.apply_counter_job(claim, actions)
            if dispatched is not None:
                action_id, resource, form, applied = dispatched
                action = actions._observe_counter(tenant_id, action_id, resource, form, applied=applied)
                result, error, known = runtime.counter_result(action)
                runtime.finish(claim, result, error_code=error, observed=known)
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
    actions = ActionService(db)
    configure_telemetry(service_name="syndra-enterprise-worker")
    worker_id = f"worker-{uuid.uuid4().hex}"
    next_registration = dict.fromkeys(tenants, 0.0)
    stop = threading.Event()

    def request_stop(*_) -> None:
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        db.open()
        db.check()
        logger.info("Worker ready in pool %s for %d configured tenants.", pool, len(tenants))
        while not stop.is_set():
            processed = False
            for tenant_id in tenants:
                if stop.is_set():
                    break
                try:
                    now = time.monotonic()
                    if now >= next_registration[tenant_id]:
                        runtime.register_worker(tenant_id, worker_id, pool)
                        next_registration[tenant_id] = now + 10
                    processed = actions.reconcile_due(tenant_id) or processed
                    processed = work_once(runtime, tenant_id, worker_id, lease_seconds=30, pool=pool) or processed
                except psycopg.Error as exc:
                    # DSNs, connection details, and payload fragments are kept out of worker logs.
                    logger.warning("Worker database operation unavailable (%s).", type(exc).__name__)
                    stop.wait(2)
                    break
            if not processed:
                stop.wait(0.5)
    finally:
        db.close()
    logger.info("Worker stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
