import os
from contextlib import asynccontextmanager, contextmanager
from time import monotonic

import anyio
from opentelemetry import metrics, trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

trace_context = TraceContextTextMapPropagator()
profile_enabled = os.getenv("SYNDRA_ENTERPRISE_PROFILE") == "1"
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


def record_queue_age(kind: str, seconds: float) -> None:
    _queue_age.record(max(0, seconds), {"syndra.runtime.kind": kind})


@asynccontextmanager
async def monitor_event_loop():
    if not profile_enabled:
        yield
        return

    async def sample():
        while True:
            expected = monotonic() + 0.1
            await anyio.sleep(0.1)
            _event_loop_delay.record(max(0, monotonic() - expected))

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
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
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
