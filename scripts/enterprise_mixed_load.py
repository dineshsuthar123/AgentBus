"""Measure concurrent journeys against the dedicated loopback Compose load fixture."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx

from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION
from agentbus.enterprise.runtime.models import digest
from scripts.enterprise_preview_acceptance import ROOT

ORIGIN = "http://127.0.0.1:17980"
PROJECT = "syndra-enterprise-load"
TENANTS = ("benchmark-alpha", "benchmark-beta")
CONNECTORS = ("load-east", "load-west")
DATABASE = os.getenv("SYNDRA_ENTERPRISE_LOAD_DATABASE", "syndra")
OPERATION = "postgres.counter.set"
ACTIONS = "/v1/actions"
RUNTIME = "/v1/runtime"
PROFILES = {
    "mixed": (
        "mcp:load-east", "mcp:load-west", "mcp:load-east", "mcp:load-west", "mcp:load-east",
        "security_read", "policy_evaluate", "counter_approve_and_verify", "workflow_execute", "security_read",
    ),
    "policy": ("policy_evaluate",),
    "gateway": ("mcp:load-east", "mcp:load-west"),
    "approved-write": ("counter_approve_and_verify",),
    "workflow": ("workflow_execute",),
}
SERVER_REFUSALS = {
    "ingress_backpressure", "queue_backpressure", "connector_quota",
    "gateway_backpressure", "policy_quota", "rate_limited",
    "execution_admission", "tenant_admission", "control_admission", "deadline_admission",
}
COMPOSE = (
    "docker", "compose", "-p", PROJECT, "--env-file", "deploy/compose/.env",
    "-f", "deploy/compose/compose.yaml", "-f", "deploy/compose/mixed-load.override.yaml",
    *(value for path in json.loads(os.getenv("SYNDRA_ENTERPRISE_LOAD_OVERRIDES", "[]"))
      for value in ("-f", str(Path(path).resolve(strict=True)))),
    "--profile", "telemetry",
)


def command(*args: str, timeout: int = 40) -> str:
    result = subprocess.run(
        args, cwd=ROOT, capture_output=True, check=True, text=True, timeout=timeout,
        env={**os.environ, "SYNDRA_STUDIO_PORT": "17980"},
    )
    return result.stdout.strip()


def compose(*args: str, timeout: int = 40) -> str:
    return command(*COMPOSE, *args, timeout=timeout)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


@dataclass(frozen=True)
class Tenant:
    id: str
    owner: str
    agent: str
    agent_token: str
    revision: int


def setup(tenant: str, previous: Tenant | None = None) -> Tenant:
    output = compose(
        "run", "--rm", "--no-deps", "-T", "migrate", "agentbus.enterprise", "bootstrap",
        "--tenant", tenant, "--name", tenant, "--principal", "load-owner", timeout=80,
    )
    owner = json.loads(output)["credential"]["token"]
    with httpx.Client(base_url=ORIGIN, headers=auth(owner), timeout=12, trust_env=False) as http:
        if previous:
            agent_id, revision = previous.agent, previous.revision
        else:
            http.patch("/v1/usage", json={"monthly_action_limit": 1_000_000}).raise_for_status()
            agent_id = http.post("/v1/agents", json={
                "name": "Disposable load agent", "capabilities": ["tools/call", OPERATION],
            }).raise_for_status().json()["id"]
            http.post("/v1/policies", json={"rules": [
                {"name": name, "operation": "tools/call", "effect": "ALLOW", "resource": f"mcp:{name}:read_status"}
                for name in CONNECTORS
            ] + [{
                "name": "Approved counter writes", "operation": OPERATION, "effect": "REQUIRE_APPROVAL",
                "approval_stages": [{"role": "owner"}],
            }]}).raise_for_status()
            existing = http.get(RUNTIME + "/workflow-definitions").raise_for_status().json()["items"]
            last = next((row["revision"] for row in existing if row["id"] == "load-digest"), 0)
            document = {"fixture": tenant, "approved": True}
            revision = http.put(RUNTIME + "/workflow-definitions/load-digest", json={
                "expected_revision": last, "name": "Load digest", "steps": [{
                    "id": "digest", "kind": "digest.verify.v1",
                    "payload": {"document": document, "expected_sha256": digest(document)},
                    "max_attempts": 2,
                }],
            }).raise_for_status().json()["revision"]
            http.put(RUNTIME + "/settings", json={
                "paused": False, "max_queued": 100, "max_running": 8,
            }).raise_for_status()
        token = http.post("/v1/agents/" + agent_id + "/credentials", json={
            "ttl_seconds": 3600,
        }).raise_for_status().json()["token"]
    return Tenant(tenant, owner, agent_id, token, revision)


class Classification(Exception):
    """An observable response class without response bodies or credentials."""


def evidence(response: httpx.Response) -> dict:
    if response.is_success:
        return response.json()
    status = response.status_code
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    detail = payload.get("detail", "") if isinstance(payload, dict) else ""
    reason = detail if isinstance(detail, str) else ""
    rpc = payload.get("error", {}) if isinstance(payload, dict) else {}
    rpc_message = rpc.get("message") if isinstance(rpc, dict) else None
    if status == 429:
        admission = response.headers.get("x-syndra-admission")
        if admission in {"execution", "tenant", "control", "deadline"}:
            category = f"{admission}_admission"
        elif reason == "Enterprise ingress is at capacity":
            category = "ingress_backpressure"
        elif reason == "RUNTIME_QUEUE_FULL":
            category = "queue_backpressure"
        elif rpc_message == "MCP connector quota exhausted":
            category = "connector_quota"
        elif rpc_message in ("MCP gateway concurrency limit reached", "MCP connector concurrency limit reached"):
            category = "gateway_backpressure"
        elif rpc_message == "MCP quota exhausted" or "limit" in reason.lower() or "budget" in reason.lower():
            category = "policy_quota"
        else:
            category = "rate_limited"
        raise Classification(category)
    raise Classification(f"http_{status}")


async def journey(http: httpx.AsyncClient, tenant: Tenant, kind: str, index: int) -> None:
    key = uuid4().hex
    owner = auth(tenant.owner)
    agent = auth(tenant.agent_token)
    if kind.startswith("mcp:"):
        result = evidence(await http.post("/v1/mcp/" + kind.removeprefix("mcp:"), headers={
            **agent, "Accept": "application/json, text/event-stream", "Mcp-Protocol-Version": VERSION,
            "Mcp-Method": "tools/call", "Mcp-Name": "read_status",
        }, json={
            "jsonrpc": "2.0", "method": "tools/call", "id": index,
            "params": {"name": "read_status", "arguments": {},
                       "_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}},
        }))
        if result.get("result", {}).get("structuredContent") != {"status": "ready"}:
            raise Classification("unexpected_mcp_result")
    elif kind == "security_read":
        evidence(await http.get("/v1/observability/summary", headers=owner))
    elif kind in {"policy_evaluate", "counter_approve_and_verify"}:
        action = {
            "agent_id": tenant.agent, "operation": OPERATION, "resource": "counter:" + key,
            "arguments": {"expected_revision": 0, "value": index}, "idempotency_key": key,
        }
        if kind == "policy_evaluate":
            result = evidence(await http.post(ACTIONS + "/evaluate", headers=agent, json=action))
            if result.get("decision") != "REQUIRE_APPROVAL":
                raise Classification("unexpected_policy")
        else:
            created = evidence(await http.post(ACTIONS + "/submit", headers=agent, json=action))
            if created.get("state") != "PENDING_APPROVAL":
                raise Classification("unexpected_approval_state")
            base = ACTIONS + "/" + created["id"]
            decision = evidence(await http.post(base + "/approvals", headers=owner, json={"decision": "approve"}))
            if decision.get("state") != "READY":
                raise Classification("approval_not_ready")
            result = evidence(await http.post(base + "/execute", headers=agent))
            if result.get("verification_state") != "VERIFIED_SUCCESS":
                raise Classification("counter_not_verified")
    else:
        run = evidence(await http.post(RUNTIME + "/workflow-runs", headers={
            **agent, "traceparent": f"00-{uuid4().hex}-{uuid4().hex[:16]}-01",
        }, json={
            "definition_id": "load-digest", "revision": tenant.revision,
            "idempotency_key": key, "attempt_budget": 2,
        }))
        route = RUNTIME + "/workflow-runs/" + run["id"]
        for _ in range(20):
            if run["status"] == "succeeded" and run["steps"][0]["result"]["match"]:
                return
            if run["status"] != "running":
                break
            await asyncio.sleep(0.5)
            run = evidence(await http.get(route, headers=agent))
        raise Classification("workflow_not_verified")


# Millisecond histogram with an overflow bucket. Memory is bounded by the number of distinct bins.
def percentile(histogram: Counter, p: float) -> int:
    target = sum(histogram.values()) * p
    cumulative = 0
    for milliseconds, count in sorted(histogram.items()):
        cumulative += count
        if cumulative >= target:
            return milliseconds
    return 0


def latency_summary(histogram: Counter) -> dict[str, int]:
    quantiles = (("p50", 0.50), ("p95", 0.95), ("p99", 0.99), ("p99_9", 0.999))
    return {name: percentile(histogram, quantile) for name, quantile in quantiles}


def connection_resources() -> dict:
    query = """
        SELECT json_build_object(
            'database_bytes', pg_database_size(current_database()),
            'sessions', (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()),
            'active', (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = 'active'),
            'waiting_on_lock', (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
                                    AND wait_event_type = 'Lock'),
            'audit_rows', (SELECT coalesce(sum(audit_sequence), 0) FROM syndra_enterprise.organizations)
        )
    """
    data = json.loads(compose("exec", "-T", "db", "psql", "-U", "syndra_preview_admin", "-d", DATABASE,
                              "-A", "-t", "-c", query))
    names = compose("ps", "--status", "running", "--format", "{{.Name}}").splitlines()
    stats = command("docker", "stats", "--no-stream", "--format", "{{json .}}", *names) if names else ""
    data["containers"] = [
        {key: item[key] for key in ("Name", "CPUPerc", "MemUsage", "BlockIO", "NetIO", "PIDs")}
        for item in map(json.loads, stats.splitlines())
    ]
    return data


def telemetry_entries(since: str) -> dict:
    result = subprocess.run(
        (*COMPOSE, "logs", "--since", since, "telemetry"), cwd=ROOT, check=True, capture_output=True,
        text=True, timeout=40, env={**os.environ, "SYNDRA_STUDIO_PORT": "17980"},
    )
    output = result.stdout + result.stderr
    return {
        "collector_span_count": sum(int(count) for count in re.findall(r'"spans":\s*(\d+)', output)),
        "collector_metric_point_count": sum(int(count) for count in re.findall(r'"data points":\s*(\d+)', output)),
    }


async def run(
    clients: int, duration: int, think_seconds: float, interrupt_at: int | None, progress_path: Path,
    *, profile: str = "mixed", arrival_rate: int | None = None,
) -> dict:
    tenants = await asyncio.gather(*(asyncio.to_thread(setup, name) for name in TENANTS))
    start_stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    samples = [{"elapsed_seconds": 0, **await asyncio.to_thread(connection_resources)}]
    failures: list[str] = []
    histograms: dict = defaultdict(Counter)
    unsuccessful = defaultdict(Counter)
    outcomes: dict = defaultdict(Counter)
    events = []
    recovered = asyncio.Event()
    tasks = []
    start = time.monotonic()
    end = start + duration
    deadline = asyncio.Event()
    mix = PROFILES[profile]

    def save_progress():
        snapshot = {
            "started_at": start_stamp, "observed_seconds": round(time.monotonic() - start, 3),
            "requested_seconds": duration, "clients": clients, "complete": False,
            "outcomes": dict(sum(outcomes.values(), Counter())), "network_events": events,
            "sampling_errors": failures, "latest_resources": samples[-1],
        }
        temp = progress_path.with_suffix(".pending")
        temp.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp.replace(progress_path)

    async def collect():
        while not deadline.is_set():
            try:
                await asyncio.wait_for(deadline.wait(), timeout=20)
                return
            except TimeoutError:
                pass
            try:
                samples.append({"elapsed_seconds": round(time.monotonic() - start, 3),
                                **await asyncio.to_thread(connection_resources)})
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                failures.append("sampling:" + type(exc).__name__)
            try:
                save_progress()
            except OSError as exc:
                failures.append("progress:" + type(exc).__name__)

    async def supervise():
        if interrupt_at is None:
            return
        await asyncio.sleep(interrupt_at)
        await asyncio.to_thread(compose, "stop", "-t", "1", "load-west")
        events.append({"peer": "load-west", "event": "stopped", "elapsed_seconds": round(time.monotonic() - start, 3)})
        try:
            await asyncio.sleep(8)
        finally:
            await asyncio.to_thread(compose, "start", "load-west")
            events.append({"peer": "load-west", "event": "started", "elapsed_seconds": round(time.monotonic() - start, 3)})
            recovered.set()

    async def renew_credentials():
        while not deadline.is_set():
            try:
                await asyncio.wait_for(deadline.wait(), timeout=1500)
            except TimeoutError:
                try:
                    tenants[:] = await asyncio.gather(*(asyncio.to_thread(setup, tenant.id, tenant) for tenant in tenants))
                except (ValueError, subprocess.SubprocessError, httpx.HTTPError) as exc:
                    failures.append("credential_refresh:" + type(exc).__name__)

    def observe(tenant: Tenant, kind: str, outcome: str, tick: float) -> None:
        bucket = (tenant.id, kind)
        outcomes[bucket][outcome] += 1
        latency = min(25_000, round((time.monotonic() - tick) * 1000))
        if outcome == "ok":
            histograms[bucket][latency] += 1
        else:
            unsuccessful[outcome][latency] += 1

    async def exercise(http: httpx.AsyncClient, index: int, kind: str, tick: float):
        tenant = tenants[index % len(tenants)]
        try:
            async with asyncio.timeout(25):
                await journey(http, tenant, kind, index)
            outcome = "ok"
        except Classification as exc:
            outcome = str(exc)
        except (httpx.RequestError, TimeoutError) as exc:
            outcome = "transport_" + type(exc).__name__
        except (ValueError, TypeError, KeyError):
            outcome = "invalid_response"
        observe(tenant, kind, outcome, tick)
        if outcome == "ok" and kind == "mcp:load-west" and recovered.is_set():
            recovered.clear()
            events.append({"peer": "load-west", "event": "first_success_after_restart",
                           "elapsed_seconds": round(time.monotonic() - start, 3)})

    async def drive(http: httpx.AsyncClient, index: int):
        operation = index
        while time.monotonic() < end:
            await exercise(http, index, mix[operation % len(mix)], time.monotonic())
            operation += 1
            await asyncio.sleep(think_seconds)

    async def offer(http: httpx.AsyncClient, rate: int):
        in_flight: set[asyncio.Task] = set()
        async with asyncio.TaskGroup() as group:
            for index in range(duration * rate):
                scheduled = start + (index / rate)
                await asyncio.sleep(max(0, scheduled - time.monotonic()))
                kind = mix[(index // len(tenants)) % len(mix)]
                if time.monotonic() >= end:
                    observe(tenants[index % len(tenants)], kind, "client_schedule_late", scheduled)
                    continue
                if len(in_flight) >= clients:
                    observe(tenants[index % len(tenants)], kind, "client_admission_full", scheduled)
                    continue
                task = group.create_task(exercise(http, index, kind, scheduled))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)

    save_progress()
    async with httpx.AsyncClient(
        base_url=ORIGIN, trust_env=False, timeout=12,
        limits=httpx.Limits(max_connections=clients, max_keepalive_connections=min(clients, 128)),
    ) as http:
        tasks.extend(asyncio.create_task(item()) for item in (collect, supervise, renew_credentials))
        try:
            if arrival_rate is None:
                await asyncio.gather(*(drive(http, index) for index in range(clients)))
            else:
                await offer(http, arrival_rate)
        finally:
            deadline.set()
            await asyncio.gather(*tasks)
    elapsed = time.monotonic() - start
    samples.append({"elapsed_seconds": round(elapsed, 3), **await asyncio.to_thread(connection_resources)})
    counters = sum(outcomes.values(), Counter())
    good = sum(histograms.values(), Counter())
    refused = sum((samples for outcome, samples in unsuccessful.items() if outcome in SERVER_REFUSALS), Counter())
    return {
        "clients": clients, "requested_seconds": duration, "elapsed_seconds": round(elapsed, 3),
        "minimum_client_idle_seconds": think_seconds if arrival_rate is None else None,
        "profile": profile, "operation_sequence": mix, "open_loop_arrivals_per_second": arrival_rate,
        "outcomes": dict(counters), "journeys_per_second": round(sum(counters.values()) / elapsed, 3),
        "successful_journeys_per_second": round(counters["ok"] / elapsed, 3),
        "success_percentiles_ms": latency_summary(good),
        "refusal_percentiles_ms": latency_summary(refused),
        "unsuccessful_percentiles_ms": {
            outcome: latency_summary(samples)
            for outcome, samples in unsuccessful.items()
        },
        "segments": [
            {"tenant": tenant, "operation": kind, "outcomes": dict(outcomes[(tenant, kind)]),
             "success_percentiles_ms": latency_summary(histograms[(tenant, kind)])}
            for tenant, kind in sorted(outcomes)
        ],
        "samples": samples, "sampling_errors": failures, "network_events": events,
        "telemetry": await asyncio.to_thread(telemetry_entries, start_stamp),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, choices=(10, 100, 1000), required=True)
    parser.add_argument("--seconds", type=int, required=True)
    parser.add_argument("--think-ms", type=int, default=250)
    parser.add_argument("--profile", choices=PROFILES, default="mixed")
    parser.add_argument("--arrival-rate", type=int, help="Fixed arrivals/s. --clients sets the in-flight limit.")
    parser.add_argument("--interrupt-at", type=int)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 10 <= args.seconds <= 3600 or not 0 <= args.think_ms <= 10_000:
        parser.error("Use 10 to 3600 seconds and 0 to 10000 milliseconds of client idle time.")
    if args.arrival_rate is not None and not 1 <= args.arrival_rate <= 500:
        parser.error("Use 1 to 500 arrivals per second for open-loop measurement.")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", DATABASE):
        parser.error("Invalid disposable benchmark database name.")
    if args.interrupt_at is not None and not 1 <= args.interrupt_at <= args.seconds - 10:
        parser.error("A peer interruption requires at least ten seconds remaining in the run.")
    source = command("git", "rev-parse", "HEAD")
    api_ids = compose("ps", "--status", "running", "-q", "api").splitlines()
    if not api_ids:
        parser.error("The benchmark has no running API replica")
    api_images = set(command("docker", "inspect", *api_ids, "--format", "{{.Image}}").splitlines())
    if len(api_images) != 1:
        parser.error("The benchmark requires one exact application image across its API replicas")
    image, = api_images
    labels = json.loads(command("docker", "image", "inspect", image, "--format", "{{json .Config.Labels}}")) or {}
    progress = args.output.with_suffix(".progress.json")
    report = asyncio.run(run(
        args.clients, args.seconds, args.think_ms / 1000, args.interrupt_at, progress,
        profile=args.profile, arrival_rate=args.arrival_rate,
    ))
    report["complete"] = True
    report["harness_commit"] = source
    report["service_commit"] = labels.get("org.opencontainers.image.revision")
    report["service_image"] = image
    report["api_replicas"] = len(api_ids)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    progress.unlink(missing_ok=True)
    print(json.dumps({k: v for k, v in report.items() if k not in {"segments", "samples"}}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
