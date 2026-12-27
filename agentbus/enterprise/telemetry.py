import json
import logging
import os
import re
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

import anyio
from opentelemetry import metrics, trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

trace_context = TraceContextTextMapPropagator()
profile_enabled = os.getenv("SYNDRA_ENTERPRISE_PROFILE") == "1"
_request_timings = os.getenv("SYNDRA_ENTERPRISE_LOAD_TIMINGS") == "1"
# Each process lifetime has its own label, including after a replica restart.
_replica = uuid4().hex if _request_timings else None
_fixture_tenants = {"benchmark-alpha": "t1", "benchmark-beta": "t2", "benchmark-gamma": "t3"}
_request_id = re.compile(rb"[a-f0-9]{32}")
_phases: ContextVar[dict | None] = ContextVar("enterprise_fixture_request_phases", default=None)
_load_log = logging.getLogger("uvicorn.error")
_meter = metrics.get_meter("syndra.enterprise.profile")
_phase_buckets = (0.0001, 0.0005, 0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30)
_phase_duration = _meter.create_histogram(
    "syndra.enterprise.phase.duration", unit="s", explicit_bucket_boundaries_advisory=_phase_buckets,
)
_event_loop_delay = _meter.create_histogram(
    "syndra.enterprise.event_loop.delay", unit="s", explicit_bucket_boundaries_advisory=_phase_buckets,
)
_queue_age = _meter.create_histogram(
    "syndra.runtime.claim.queue_age", unit="s", explicit_bucket_boundaries_advisory=(*_phase_buckets, 60, 300, 3600),
)


def record_phase(phase: str, start: float, *, outcome: str = "ok") -> None:
    duration = monotonic() - start
    attributes = {"syndra.phase": phase, "syndra.outcome": outcome}
    _phase_duration.record(duration, attributes)
    phases = _phases.get()
    if phases is not None:
        sample = phases.setdefault(phase, {"count": 0, "ms": 0.0})
        sample["count"] += 1
        sample["ms"] += round(duration * 1000, 3)
    span = trace.get_current_span()
    if span.is_recording():
        span.add_event("syndra.phase", {**attributes, "syndra.duration_seconds": duration})


@contextmanager
def measure_phase(phase: str):
    if not profile_enabled:
        yield
        return
    start = monotonic()
    outcome = "ok"
    try:
        yield
    except BaseException:
        outcome = "aborted"
        raise
    finally:
        record_phase(phase, start, outcome=outcome)
        if phase in {"db.organization_lock", "db.authority_shared_lock", "db.audit_head_lock"} and outcome == "ok":
            acquired = _acquired.get()
            if acquired is not None:
                acquired.setdefault(phase, monotonic())


_acquired: ContextVar[dict | None] = ContextVar("load_lock_start", default=None)


@contextmanager
def transaction_phases():
    """Measure through context exit, including validation and commit confirmation."""
    if _phases.get() is None:
        yield None
        return
    acquired: dict = {}
    token = _acquired.set(acquired)
    try:
        yield acquired
    finally:
        _acquired.reset(token)
        for phase, start in acquired.items():
            record_phase(phase + ".to_transaction_exit", start)


@contextmanager
def load_request_timing(headers: list[tuple[bytes, bytes]], *, control: bool):
    request_ids = [value for key, value in headers if key == b"x-syndra-bench-id"] if _request_timings else []
    if (len(request_ids) != 1 or not _request_id.fullmatch(request_ids[0])
            or (not control and request_ids[0][-1:] != b"0")):
        yield None
        return
    record = {"id": request_ids[0].decode("ascii"), "lane": "control" if control else "execution",
              "epoch_s": time(), "replica": _replica}
    phases: dict = {}
    marker = _phases.set(phases)
    start = monotonic()
    try:
        yield record
    finally:
        _phases.reset(marker)
        record.update(occupied_ms=round((monotonic() - start) * 1000, 3), phases=phases)
        _load_log.info("syndra-load %s", json.dumps(record, separators=(",", ":")))


def record_queue_age(kind: str, seconds: float) -> None:
    _queue_age.record(max(0, seconds), {"syndra.runtime.kind": kind})


def _cpu_accounting() -> dict[str, int]:
    try:
        values = Path("/sys/fs/cgroup/cpu.stat").read_text("ascii")
        return {k: int(v) for k, v in (s.split() for s in values.splitlines())
                if k in {"usage_usec", "nr_periods", "nr_throttled", "throttled_usec"}}
    except (OSError, ValueError):
        return {}


@contextmanager
def load_claim_timing(tenant: str):
    """Collect worker phases only when the isolated load fixture enables timing."""
    if not _request_timings:
        yield None
        return
    phases: dict = {}
    token = _phases.set(phases)
    observation = {"epoch_s": time(), "phases": phases, "claimed": None,
                   "worker": _replica, "tenant": _fixture_tenants.get(tenant, "other")}
    try:
        yield observation
    finally:
        _phases.reset(token)
        _load_log.info("syndra-load-claim %s", json.dumps(observation, separators=(",", ":")))


@asynccontextmanager
async def monitor_event_loop():
    if not profile_enabled:
        yield
        return

    async def sample():
        observations = []
        while True:
            expected = monotonic() + 0.1
            await anyio.sleep(0.1)
            delay = max(0, monotonic() - expected)
            _event_loop_delay.record(delay)
            if _request_timings:
                observations.append(round(delay * 1000, 3))
                if len(observations) >= 100:
                    _load_log.info("syndra-load-loop %s", json.dumps({
                        "epoch_s": time(), "cpu": _cpu_accounting(), "replica": _replica,
                        "samples": len(observations), "max_ms": max(observations),
                        "p95_ms": sorted(observations)[94],
                    }, separators=(",", ":")))
                    observations.clear()

    async with anyio.create_task_group() as group:
        group.start_soon(sample)
        try:
            yield
        finally:
            group.cancel_scope.cancel()


def configure_telemetry(service_name: str = "syndra-enterprise") -> None:
    if not any(os.getenv(key) for key in (
        "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    )):
        return
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    if isinstance(trace.get_tracer_provider(), TracerProvider):
        return
    resource = Resource.create({"service.name": service_name})
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(timeout=3)))
        trace.set_tracer_provider(provider)
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"):
        reader = PeriodicExportingMetricReader(OTLPMetricExporter(timeout=3), export_interval_millis=15000)
        metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
