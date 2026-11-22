"""Optional latency and throughput profiles using real PostgreSQL and HTTP peers."""

from __future__ import annotations

import json
import math
import os
import platform
import subprocess
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

anyio = pytest.importorskip("anyio")
httpx = pytest.importorskip("httpx")
psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from test_control_plane import add_agent, client, network_app, success, tenants  # noqa: F401
from test_gateway_scaling import _catalog, _wire

from agentbus.enterprise import gateway


def _peak_working_set() -> int:
    if os.name == "nt":
        return int(subprocess.check_output(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                f"(Get-Process -Id {os.getpid()}).PeakWorkingSet64",
            ],
            text=True, timeout=8,
        ))
    import resource

    native = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return native if platform.system() == "Darwin" else native * 1024


def _percentile(samples: list[float], percentile: float) -> float:
    ordered = sorted(samples)
    return round(ordered[math.ceil(len(ordered) * percentile) - 1], 3)


@pytest.mark.skipif(
    not os.getenv("SYNDRA_GATEWAY_LOAD_REPORT"),
    reason="Set SYNDRA_GATEWAY_LOAD_REPORT to run the optional network load profile",
)
def test_gateway_two_replica_network_load(tenants, tmp_path, monkeypatch):
    (organization, _), defaults = tenants
    tenant = organization["tenant_id"]
    counters = {"active": 0, "peak_active": 0}
    connections: set[tuple[str, int]] = set()
    counter_lock = threading.Lock()

    authority_errors: Counter[tuple[str, str]] = Counter()
    authority_call = gateway._authority_call

    async def observed_authority_call(method, *args):
        try:
            return await authority_call(method, *args)
        except gateway.GatewayError as error:
            if error.status >= 500:
                # Emit only a phase and exception class. Inputs and credentials
                # are intentionally absent from benchmark artifacts.
                phase = method.__name__
                kind = type(error.__cause__).__name__
                with counter_lock:
                    authority_errors[phase, kind] += 1
            raise

    monkeypatch.setattr(gateway, "_authority_call", observed_authority_call)

    def upstream(endpoint: str, stream: bool) -> FastAPI:
        app = FastAPI()

        @app.post("/mcp")
        async def read(request: Request):
            body = await request.json()
            with counter_lock:
                counters["active"] += 1
                counters["peak_active"] = max(counters["peak_active"], counters["active"])
                connections.add((endpoint, request.client.port))
            try:
                # Equalize the work of the JSON and request-scoped SSE fixtures.
                await anyio.sleep(0.02)
                response = {
                    "jsonrpc": "2.0", "id": body["id"],
                    "result": {"resultType": "complete", "content": [{"type": "text", "text": endpoint}]},
                }
            finally:
                with counter_lock:
                    counters["active"] -= 1
            if not stream:
                return response

            async def events():
                yield b": keepalive\n\n"
                yield f"data: {json.dumps(response)}\n\n".encode("utf-8")

            return StreamingResponse(events(), media_type="text/event-stream")

        return app

    with network_app(upstream("json", False)) as json_url, network_app(upstream("sse", True)) as sse_url:
        path = tmp_path / "benchmark-connectors.json"
        routes = [
            {**_catalog(tenant, "bench-json", json_url + "/mcp", 10000), "max_inflight": 64},
            {**_catalog(tenant, "bench-sse", sse_url + "/mcp", 10000), "max_inflight": 64},
        ]
        path.write_text(json.dumps(routes), encoding="utf-8")
        settings = replace(defaults, mcp_connectors=str(path))
        with network_app(settings) as primary, network_app(settings) as secondary:
            with client(primary, organization["credential"]["token"]) as owner:
                _, credential = add_agent(owner, "tools/call")
                success(owner.post("/v1/policies", json={"rules": [{
                    "name": "Allow benchmark reads", "operation": "tools/call", "effect": "ALLOW",
                }]}), 201)

            async def profile(concurrency: int) -> dict:
                async with (
                    httpx.AsyncClient(base_url=primary, trust_env=False, timeout=15,
                                      headers={"Authorization": "Bearer " + credential["token"]}) as first,
                    httpx.AsyncClient(base_url=secondary, trust_env=False, timeout=15,
                                      headers={"Authorization": "Bearer " + credential["token"]}) as second,
                ):
                    responses: list[tuple[int, float]] = []

                    async def send(index: int) -> None:
                        started = time.perf_counter()
                        response = await _wire(
                            first if index % 2 == 0 else second,
                            "bench-json" if index % 4 < 2 else "bench-sse", concurrency * 100 + index,
                        )
                        elapsed = (time.perf_counter() - started) * 1000
                        if response.status_code == 200:
                            assert response.json()["result"]["resultType"] == "complete"
                        responses.append((response.status_code, elapsed))

                    with counter_lock:
                        connections.clear()
                        counters["peak_active"] = 0
                        authority_errors.clear()
                    begin_cpu, begin = time.process_time(), time.perf_counter()
                    for batch in range(3):
                        async with anyio.create_task_group() as group:
                            for n in range(concurrency):
                                group.start_soon(send, batch * concurrency + n)
                    elapsed = time.perf_counter() - begin
                    cpu_seconds = time.process_time() - begin_cpu
                    statuses = dict(Counter(code for code, _ in responses))
                    samples = [latency for _, latency in responses]
                    with counter_lock:
                        observed_connections = len(connections)
                        peak_upstream = counters["peak_active"]
                        failures = [
                            {"phase": phase, "exception_class": kind, "count": count}
                            for (phase, kind), count in sorted(authority_errors.items())
                        ]
                    return {
                        "concurrency": concurrency, "requests": len(samples), "statuses": statuses,
                        "elapsed_seconds": round(elapsed, 3), "requests_per_second": round(len(samples) / elapsed, 2),
                        "latency_ms": {
                            "p50": _percentile(samples, 0.50), "p95": _percentile(samples, 0.95),
                            "p99": _percentile(samples, 0.99),
                        },
                        "test_process_cpu_seconds": round(cpu_seconds, 3),
                        "test_process_peak_working_set_bytes": _peak_working_set(),
                        "distinct_upstream_socket_pairs": observed_connections,
                        "peak_simultaneous_upstream_handlers": peak_upstream,
                        "authority_failures": failures,
                    }

            with psycopg.connect(settings.dsn) as database:
                postgres = database.execute("SHOW server_version").fetchone()[0]
            source = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=5).strip()
            report = {
                "schema_version": 1, "source_commit": source, "python": platform.python_version(),
                "postgres": postgres, "os": platform.platform(), "logical_cores": os.cpu_count(),
                "replicas": 2, "upstreams": ["json", "sse"], "upstream_fixed_delay_ms": 20,
                "profiles": [anyio.run(profile, concurrency) for concurrency in (10, 100)],
            }
    Path(os.environ["SYNDRA_GATEWAY_LOAD_REPORT"]).write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8",
    )
    for result in report["profiles"]:
        assert result["statuses"] == {200: result["requests"]}, result
