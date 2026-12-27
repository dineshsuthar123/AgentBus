"""Measure concurrent journeys against the dedicated loopback Compose load fixture."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from psycopg.rows import dict_row

from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION
from agentbus.enterprise.runtime.models import digest
from scripts.enterprise_control_observation import observe_authorization
from scripts.enterprise_load_diagnostics import observe_database
from scripts.enterprise_preview_acceptance import ROOT
from scripts.enterprise_workflow_evidence import MAX_POLLS, WorkflowJournal, WorkflowObservation

ORIGIN = "http://127.0.0.1:17980"
PROJECT = os.getenv("SYNDRA_ENTERPRISE_LOAD_PROJECT", "syndra-enterprise-load")
if not re.fullmatch(r"syndra-enterprise-load(?:-[0-9a-f]{8})?", PROJECT):
    raise ValueError("Unexpected disposable load project")
METRICS_DSN = os.getenv("SYNDRA_ENTERPRISE_LOAD_METRICS_DSN")
SLOW_STREAM = os.getenv("SYNDRA_ENTERPRISE_LOAD_SLOW_STREAM") == "1"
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
    "policy-denied": ("policy_denied",),
    "gateway": ("mcp:load-east", "mcp:load-west"),
    "approved-write": ("counter_approve_and_verify",),
    "workflow": ("workflow_execute",),
    "pressure": ("mcp:load-east", "mcp:load-west", "counter_approve_and_verify", "security_read", "workflow_execute"),
    "degradation": ("mcp:load-east", "mcp:load-west", "counter_approve_and_verify", "security_read", "workflow_execute"),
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


def setup(tenant: str, sampler: ResourceSampler, previous: Tenant | None = None) -> Tenant:
    output = sampler.bootstrap(tenant, (
        "--no-deps", "-T", "migrate", "agentbus.enterprise", "bootstrap",
        "--tenant", tenant, "--name", tenant, "--principal", "load-owner",
    ))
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


def renew_agent(previous: Tenant) -> Tenant:
    """Use the unexpired owner authorization and existing public agent-credential API."""
    with httpx.Client(base_url=ORIGIN, headers=auth(previous.owner), timeout=12, trust_env=False) as http:
        token = http.post(f"/v1/agents/{previous.agent}/credentials", json={
            "ttl_seconds": 3600,
        }).raise_for_status().json()["token"]
        identity = http.get("/v1/me", headers=auth(token)).raise_for_status().json()
        if identity.get("agent_id") != previous.agent or token == previous.agent_token:
            raise ValueError("Renewed workload identity mismatch")
    return Tenant(previous.id, previous.owner, previous.agent, token, previous.revision)


async def measure_renewal(tenants, mode, sampler):
    if mode not in {"api", "bootstrap"}:
        raise ValueError("Invalid renewal fixture")
    started = time.perf_counter()
    refreshed = await asyncio.gather(*(
        asyncio.to_thread(renew_agent, tenant) if mode == "api"
        else asyncio.to_thread(setup, tenant.id, sampler, tenant) for tenant in tenants
    ))
    tenants[:] = refreshed
    return {"duration_ms": round((time.perf_counter() - started) * 1000, 3), "fixture": mode}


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
    if status in {402, 423} and "subscription" in (reason or str(rpc_message)).lower():
        raise Classification("entitlement_inactive")
    if status == 403:
        block = (reason or str(rpc_message)).lower()
        raise Classification("policy_denial" if "policy" in block else "authorization_denied")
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
        elif reason.startswith("Plan ") and "limit" in reason:
            category = "entitlement_limit"
        elif rpc_message == "MCP quota exhausted" or "limit" in reason.lower() or "budget" in reason.lower():
            category = "policy_quota"
        else:
            category = "rate_limited"
        raise Classification(category)
    raise Classification(f"http_{status}")


@dataclass(slots=True)
class Attempt:
    admitted: bool = False
    write_unresolved: bool = False
    workflow: WorkflowObservation | None = None

    def accept(self, response: httpx.Response) -> dict:
        return self.accept_payload(evidence(response))

    def accept_payload(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise Classification("invalid_response")
        if payload.get("error") is not None:
            raise Classification("mcp_rpc_rejected")
        self.admitted = True
        return payload


async def journey(http: httpx.AsyncClient, tenant: Tenant, kind: str, index: int, attempt: Attempt) -> None:
    key = uuid4().hex
    owner = auth(tenant.owner)
    agent = auth(tenant.agent_token)
    if kind.startswith("mcp:"):
        stream = SLOW_STREAM and kind == "mcp:load-east"
        meta = {META_VERSION: VERSION, META_CAPABILITIES: {}}
        if stream:
            meta["progressToken"] = key
        response = await http.post("/v1/mcp/" + kind.removeprefix("mcp:"), headers={
            **agent, "Accept": "application/json, text/event-stream", "Mcp-Protocol-Version": VERSION,
            "Mcp-Method": "tools/call", "Mcp-Name": "read_status",
        }, json={
            "jsonrpc": "2.0", "method": "tools/call", "id": index,
            "params": {"name": "read_status", "arguments": {},
                       "_meta": meta},
        })
        if stream and response.is_success and response.headers.get("content-type", "").startswith("text/event-stream"):
            stream_events = [json.loads(line.removeprefix("data: ")) for line in response.text.splitlines()
                             if line.startswith("data: ")]
            progress = [event for event in stream_events if event.get("method") == "notifications/progress"]
            if not progress or progress[0].get("params", {}).get("progressToken") != key:
                raise Classification("expected_stream_progress_missing")
            result = attempt.accept_payload(stream_events[-1])
        else:
            result = attempt.accept(response)
        if stream and not response.headers.get("content-type", "").startswith("text/event-stream"):
            raise Classification("expected_stream_missing")
        if result.get("result", {}).get("structuredContent") != {"status": "ready"}:
            raise Classification("unexpected_mcp_result")
    elif kind == "security_read":
        attempt.accept(await http.get("/v1/observability/summary", headers=owner))
    elif kind in {"policy_evaluate", "policy_denied", "counter_approve_and_verify"}:
        action = {
            "agent_id": tenant.agent, "operation": "fixture.denied" if kind == "policy_denied" else OPERATION,
            "resource": "counter:" + key,
            "arguments": {"expected_revision": 0, "value": index}, "idempotency_key": key,
        }
        if kind in {"policy_evaluate", "policy_denied"}:
            result = attempt.accept(await http.post(ACTIONS + "/evaluate", headers=agent, json=action))
            expected = "DENY" if kind == "policy_denied" else "REQUIRE_APPROVAL"
            if result.get("decision") != expected:
                raise Classification("policy_denial" if result.get("decision") == "DENY" else "unexpected_policy")
        else:
            created = attempt.accept(await http.post(ACTIONS + "/submit", headers=agent, json=action))
            if created.get("state") != "PENDING_APPROVAL":
                raise Classification("unexpected_approval_state")
            base = ACTIONS + "/" + created["id"]
            decision = evidence(await http.post(base + "/approvals", headers=owner, json={"decision": "approve"}))
            if decision.get("state") != "READY":
                raise Classification("approval_not_ready")
            attempt.write_unresolved = True
            response = await http.post(base + "/execute", headers=agent)
            if response.status_code in {401, 403, 409, 423, 429}:
                attempt.write_unresolved = False
            result = evidence(response)
            state = result.get("verification_state")
            if state in {"VERIFIED_SUCCESS", "VERIFIED_FAILURE", "PARTIAL_SUCCESS", "CONFLICT", "CANCELLED_BEFORE_EFFECT"}:
                attempt.write_unresolved = False
            if state != "VERIFIED_SUCCESS":
                raise Classification({
                    "UNCERTAIN": "effect_uncertain", "UNVERIFIABLE": "effect_unverifiable",
                    "PARTIAL_SUCCESS": "effect_partial", "CONFLICT": "effect_conflict",
                }.get(state, "counter_not_verified"))
    else:
        observation = WorkflowObservation(tenant.id, "agent." + tenant.agent, tenant.revision, key)
        attempt.workflow = observation
        response = await http.post(RUNTIME + "/workflow-runs", headers={
            **agent, "traceparent": f"00-{uuid4().hex}-{uuid4().hex[:16]}-01",
        }, json={
            "definition_id": "load-digest", "revision": tenant.revision,
            "idempotency_key": key, "attempt_budget": 2,
        })
        observation.last_http_status = response.status_code
        run = attempt.accept(response)
        while True:
            verdict = observation.evaluate(run)
            if verdict == "ok":
                return
            if verdict != "running":
                raise Classification(verdict)
            if observation.polls == MAX_POLLS:
                raise Classification("workflow_not_observed")
            await asyncio.sleep(0.5)
            observation.polls += 1
            observation.last_http_status = None
            response = await http.get(f"{RUNTIME}/workflow-runs/{observation.run_id}", headers=agent)
            observation.last_http_status = response.status_code
            run = evidence(response)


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


class ResourceSampler:
    """Keep the service sample independent of owned, auto-removed bootstrap jobs."""

    def __init__(self):
        self.ha = os.getenv("SYNDRA_ENTERPRISE_LOAD_HA_STATS", "").split()
        self.required: set[str] | None = None
        self.outage: str | None = None
        self.identities: dict[str, str] = {}
        self.bootstraps: dict[str, dict] = {}
        if PROJECT != "syndra-enterprise-load":
            roles = {"api-1", "api-2", "worker-1", "worker-2", "studio-1", "telemetry-1", "load-east-1", "load-west-1"}
            if METRICS_DSN:
                prefix = self.ha[0].rsplit("-", 2)[0] if self.ha else ""
                if (not re.fullmatch(r"syndra-patroni-qualification-[0-9a-f]{12}", prefix)
                        or len(self.ha) != 4 or set(self.ha) != {f"{prefix}-{role}-1" for role in ("pg1", "pg2", "pg3", "etcd")}):
                    raise ValueError("Incomplete synchronous resource inventory")
            else:
                roles.add("db-1")
            self.required = {f"{PROJECT}-{role}" for role in roles}

    def bootstrap(self, tenant, args):
        name = f"{PROJECT}-migrate-run-{uuid4().hex}"
        record = {"name": name, "tenant": tenant, "started_epoch_s": time.time(), "exit": None}
        self.bootstraps[name] = record
        try:
            output = compose("run", "--rm", "--name", name, *args, timeout=80)
        except subprocess.CalledProcessError as exc:
            record["exit"] = exc.returncode
            raise
        else:
            record["exit"] = 0
            return output
        finally:
            record["finished_epoch_s"] = time.time()

    @staticmethod
    def stats(names):
        if not names or len(set(names)) != len(names):
            raise ValueError("Empty or duplicate container inventory")
        output = command("docker", "stats", "--no-stream", "--format", "{{json .}}", *names)
        fields = ("Name", "CPUPerc", "MemUsage", "BlockIO", "NetIO", "PIDs")
        rows = []
        for line in output.splitlines():
            item = json.loads(line)
            if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) and item[k].strip() not in {"", "--"} for k in fields
            ):
                raise ValueError("Incomplete resource fields")
            rows.append({k: item[k] for k in fields})
        if Counter(r["Name"] for r in rows) != Counter(names):
            raise ValueError("Missing, duplicate or unexpected container stats")
        return rows

    def transient(self, name):
        try:
            row, = self.stats([name])
        except subprocess.CalledProcessError as exc:
            # Only an owned --rm job whose container demonstrably disappeared
            # may lack statistics. Its process exit is also required at drain.
            remaining = compose("ps", "--all", "--format", "{{.Name}}").splitlines()
            if name in remaining or not self.required.issubset(remaining):
                raise
            return {"name": name, "status": "removed_before_read", "stats_exit": exc.returncode}
        return {"name": name, "status": "observed", "stats": row}

    def sample(self):
        outage = self.outage
        lines = compose("ps", "--status", "running", "--no-trunc", "--format", "{{.Name}} {{.ID}}").splitlines()
        live = {}
        for line in lines:
            name, identity = line.split()
            if name in live or not name.startswith(PROJECT + "-") or not re.fullmatch("[a-f0-9]{64}", identity):
                raise ValueError("Invalid resource identity")
            live[name] = identity
        jobs = [name for name in live if name in self.bootstraps]
        stable = [name for name in live if name not in jobs]
        if self.required is None:
            self.required = set(stable)
        if not self.identities:
            self.identities = {name: live[name] for name in stable}
        if outage and outage not in self.required:
            matches = [name for name, identity in self.identities.items() if identity.startswith(outage)]
            if len(matches) != 1:
                raise ValueError("Unidentified planned outage")
            outage, = matches
        if any(self.identities.get(name) != live[name] for name in stable):
            raise ValueError("Changed resource identity")
        if not self.required or set(stable) != self.required - ({outage} if outage else set()):
            raise ValueError("Running fixture differs from required inventory")
        names = stable + self.ha
        if jobs:
            with ThreadPoolExecutor(max_workers=3) as pool:
                transient = [pool.submit(self.transient, name) for name in jobs]
                rows = self.stats(names)
                extras = [job.result() for job in transient]
        else:
            rows, extras = self.stats(names), []
        return {"containers": rows, "bootstraps": extras, "planned_stop": outage}


def connection_resources(sampler: ResourceSampler) -> dict:
    query = """
        SELECT json_build_object(
            'database_bytes', pg_database_size(current_database()),
            'sessions', (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()),
            'active', (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = 'active'),
            'waiting_on_lock', (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
                                    AND wait_event_type = 'Lock'),
            'audit_rows', (SELECT coalesce(sum(audit_sequence), 0) FROM syndra_enterprise.organizations),
            'ready_jobs', (SELECT count(*) FROM syndra_enterprise.runtime_jobs
                           WHERE status = 'queued' AND available_at <= clock_timestamp()),
            'oldest_ready_job_ms', (SELECT coalesce(extract(epoch FROM clock_timestamp() - min(available_at)) * 1000, 0)
                                    FROM syndra_enterprise.runtime_jobs
                                    WHERE status = 'queued' AND available_at <= clock_timestamp())
        )
    """
    if METRICS_DSN:
        with psycopg.connect(METRICS_DSN, autocommit=True, row_factory=dict_row) as conn:
            data = conn.execute(query).fetchone()["json_build_object"]
            data.update(conn.execute("""
                SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0')::bigint AS wal_position_bytes,
                       (SELECT to_jsonb(w) FROM pg_stat_wal w) AS wal,
                       (SELECT row_to_json(c) FROM pg_stat_checkpointer c) AS checkpointer,
                       (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
                        AND wait_event = 'SyncRep') AS sync_waiters
            """).fetchone())
    else:
        data = json.loads(compose("exec", "-T", "db", "psql", "-U", "syndra_preview_admin", "-d", DATABASE,
                                  "-A", "-t", "-c", query))
    data.update(sampler.sample())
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
    *, profile: str = "mixed", arrival_rate: int | None = None, warmup_seconds: int = 0,
    target_deadline_ms: int = 4_630, fault_target: str = "load-west",
    journal: WorkflowJournal | None = None,
) -> dict:
    soak = os.getenv("SYNDRA_QUALIFICATION_WORKER_SOAK") == "1"
    if soak and (duration != 600 or profile != "degradation" or not METRICS_DSN
                 or not re.fullmatch(r"syndra-enterprise-load-[0-9a-f]{8}", PROJECT)):
        raise ValueError("Worker soak requires the disposable 600-second synchronous profile")
    if profile == "degradation" and not METRICS_DSN:
        raise ValueError("The degradation fixture needs an independent database read for the owned dispatch probes")
    names = (*TENANTS, "benchmark-gamma") if profile == "degradation" else TENANTS
    sampler = ResourceSampler()
    tenants = await asyncio.gather(*(asyncio.to_thread(setup, name, sampler) for name in names))
    controller = await asyncio.to_thread(setup, "benchmark-control", sampler) if profile == "degradation" else None
    control_actions = []
    preissued = None
    if controller is not None:
        async with httpx.AsyncClient(base_url=ORIGIN, trust_env=False, timeout=12) as ready_client:
            preissued = evidence(await ready_client.post(
                f"/v1/agents/{tenants[1].agent}/credentials", headers=auth(tenants[1].owner), json={"ttl_seconds": 3600},
            ))
            (await ready_client.get("/v1/me", headers=auth(preissued["token"]))).raise_for_status()
            for _ in range(2):
                resource, key = "counter:" + uuid4().hex, uuid4().hex
                action = evidence(await ready_client.post(ACTIONS + "/submit", headers=auth(controller.agent_token), json={
                    "agent_id": controller.agent, "operation": OPERATION, "resource": resource,
                    "arguments": {"expected_revision": 0, "value": 1}, "idempotency_key": key,
                }))
                action_id = action["id"]
                ready = evidence(await ready_client.post(f"{ACTIONS}/{action_id}/approvals",
                                                         headers=auth(controller.owner), json={"decision": "approve"}))
                if ready.get("state") != "READY":
                    raise RuntimeError("The isolated control probe requires two previously authorized actions")
                control_actions.append({"tenant": controller.id, "action_id": action_id, "resource": resource,
                                        "idempotency_key": key})
    calibration = os.getenv("SYNDRA_LOAD_OBSERVER_CALIBRATION") == "1"
    renewals = []
    if calibration:
        if profile != "degradation" or duration != 35 or soak:
            raise ValueError("Renewal calibration requires the separate healthy profile")
        for mode in ("bootstrap", "api", "api", "bootstrap"):
            renewals.append(await measure_renewal(tenants, mode, sampler))
    start_stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    samples = [{"elapsed_seconds": 0, **await asyncio.to_thread(connection_resources, sampler)}]
    failures: list[str] = []
    histograms: dict = defaultdict(Counter)
    unsuccessful = defaultdict(Counter)
    refused_by_segment = defaultdict(Counter)
    client_headers = defaultdict(Counter)
    control_timings: dict[str, dict] = {}
    control_observations: dict[str, dict] = {}
    outcomes: dict = defaultdict(Counter)
    accounting: dict = defaultdict(Counter)
    schedule_histograms: dict = defaultdict(Counter)
    events = []
    recovered = asyncio.Event()
    tasks = []
    offers = []
    # Same order as offers. Each position is one measured journey's ordered
    # synthetic HTTP IDs, including failed sends. No paths or request payloads.
    request_steps = []
    steps: ContextVar[list[str] | None] = ContextVar("fixture_steps", default=None)
    wait_samples = []
    stop_sampler = threading.Event()
    diagnostics = os.getenv("SYNDRA_QUALIFICATION_DIAGNOSTICS") == "1"
    if diagnostics and (duration > 600 or (arrival_rate or 0) * duration > 15_000):
        raise ValueError("Diagnostics require a bounded qualification plan")
    warmup_start = time.monotonic()
    start_epoch = time.time() + warmup_seconds
    start = warmup_start + warmup_seconds
    end = start + duration
    deadline = asyncio.Event()
    mix = PROFILES[profile]

    def save_progress():
        snapshot = {
            "started_at": start_stamp, "observed_seconds": round(time.monotonic() - start, 3),
            "requested_seconds": duration, "clients": clients, "complete": False,
            "outcomes": dict(sum(outcomes.values(), Counter())),
            "journey_accounting": dict(sum(accounting.values(), Counter())), "network_events": events,
            "sampling_errors": failures, "latest_resources": samples[-1],
            "bootstrap_lifetimes": list(sampler.bootstraps.values()),
            "offers": offers, "database_wait_samples": wait_samples,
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
                                **await asyncio.to_thread(connection_resources, sampler)})
            except (ValueError, OSError, subprocess.SubprocessError, psycopg.Error) as exc:
                if isinstance(exc, subprocess.CalledProcessError):
                    operation = "stats" if exc.cmd[:2] == ("docker", "stats") else "compose"
                    failures.append(f"sampling:{operation}:exit={exc.returncode}")
                else:
                    failures.append("sampling:" + type(exc).__name__)
            try:
                save_progress()
            except OSError as exc:
                failures.append("progress:" + type(exc).__name__)

    async def supervise():
        if interrupt_at is None:
            return
        await asyncio.sleep(warmup_seconds + interrupt_at)
        if fault_target == "api-replica":
            replicas = sorted((await asyncio.to_thread(compose, "ps", "--status", "running", "-q", "api")).splitlines())
            if len(replicas) < 2 or not re.fullmatch(r"[0-9a-f]{12,64}", replicas[0]):
                raise RuntimeError("The disposable load project needs two API replicas for replica interruption")
            await asyncio.to_thread(command, "docker", "stop", "-t", "1", replicas[0])
        else:
            await asyncio.to_thread(compose, "stop", "-t", "1", "load-west")
        sampler.outage = replicas[0] if fault_target == "api-replica" else f"{PROJECT}-load-west-1"
        events.append({"peer": fault_target, "event": "stopped", "elapsed_seconds": round(time.monotonic() - start, 3)})
        try:
            await asyncio.sleep(8)
        finally:
            if fault_target == "api-replica":
                await asyncio.to_thread(command, "docker", "start", replicas[0])
            else:
                await asyncio.to_thread(compose, "start", "load-west")
                recovered.set()
            sampler.outage = None
            events.append({"peer": fault_target, "event": "started", "elapsed_seconds": round(time.monotonic() - start, 3)})

    async def revoke_fixture_credential(http: httpx.AsyncClient):
        if profile not in ("pressure", "degradation"):
            return
        await asyncio.sleep(warmup_seconds + (interrupt_at + 2 if interrupt_at is not None else 10))
        tenant = tenants[1]
        credentials = "/v1/agents/" + tenant.agent + "/credentials"
        before = time.monotonic()
        observation = {"tenant": tenant.id, "event": "credential_revocation_probe"}
        targets = {}
        try:
            issued_response, issued_request = await timed_control(http, "issue", "POST", credentials, auth(tenant.owner),
                                                                  json={"ttl_seconds": 60})
            if issued_response is None:
                raise Classification(issued_request["transport_error"])
            issued = evidence(issued_response)
            targets["revoke"] = (tenant.id, issued["id"])
            await revoke_and_observe(http, "revoke", tenant, credentials, issued)
            first_attempt = control_timings.get("first_use_after_revoke_response")
            last = first_attempt or control_timings["revoke"]
            observation["status"] = control_timings["revoke"].get("response_status")
            if first_attempt:
                observation["revoked_credential_status"] = first_attempt.get("response_status")
            # Preserve the historical issue/revoke/first-use sequence boundary.
            observation["sequence_end"] = round((last["finish_after_measurement_s"] + start - before) * 1000, 3)
            observation["elapsed_seconds"] = round(last["finish_after_measurement_s"], 3)
        except Classification as exc:
            observation["error"] = str(exc)
        except (httpx.RequestError, ValueError, TypeError, KeyError) as exc:
            observation["error"] = type(exc).__name__
        sequence_ms = observation.pop("sequence_end", round((time.monotonic() - before) * 1000, 3))
        observation.setdefault("elapsed_seconds", round(time.monotonic() - start, 3))
        events.append({**observation, "latency_ms": sequence_ms})
        if controller is not None:
            try:
                targets["revoke_preissued"] = (tenant.id, preissued["id"])
                await revoke_and_observe(http, "revoke_preissued", tenant, credentials, preissued)
                await lockdown_cancel(http, targets)
            except (Classification, httpx.RequestError, ValueError, KeyError) as exc:
                failures.append("independent_controls:" + type(exc).__name__)
        if METRICS_DSN and targets:
            try:
                await asyncio.to_thread(correlate_audit, targets)
            except (psycopg.Error, ValueError) as exc:
                failures.append("control_audit:" + type(exc).__name__)

    def correlate_audit(targets):
        kinds = {"revoke": "credential.revoked", "revoke_preissued": "credential.revoked",
                 "lockdown": "security.lockdown.updated", "cancel": "action.cancelled"}
        with psycopg.connect(METRICS_DSN, autocommit=True, row_factory=dict_row) as conn:
            for phase, (tenant, target) in targets.items():
                event = conn.execute("""
                    SELECT a.sequence, a.created_at, e.dispatch_epoch FROM syndra_enterprise.audit_events a
                    LEFT JOIN syndra_enterprise.organization_dispatch_epochs e ON e.tenant_id = a.tenant_id
                    WHERE a.tenant_id = %s AND a.target_id = %s AND a.kind = %s
                    ORDER BY sequence DESC LIMIT 1
                """, (tenant, target, kinds[phase])).fetchone()
                if event:
                    control_timings[phase]["observed_committed_audit_event"] = {
                        "sequence": event["sequence"], "created_at_before_commit": event["created_at"].isoformat(),
                        "observed_tenant_dispatch_epoch": event["dispatch_epoch"],
                    }

    async def timed_control(http, phase, method, path, authorization, *, time_limit=12, **kwargs):
        now = time.monotonic()
        request_id = uuid4().hex[:-1] + "0"
        observation = {"request_id": request_id, "started_at": datetime.now(UTC).isoformat(),
                       "start_after_measurement_s": round(now - start, 6)}
        control_timings[phase] = observation
        response = None
        try:
            async with asyncio.timeout(time_limit):
                response = await http.request(method, path, headers={**authorization, "X-Syndra-Bench-Id": request_id},
                                              **kwargs)
        except (TimeoutError, httpx.RequestError) as error:
            observation["transport_error"] = type(error).__name__
        finished = time.monotonic()
        observation.update(finish_after_measurement_s=round(finished - start, 6),
                           elapsed_ms=round((finished - now) * 1000, 3))
        if response is not None:
            observation.update(response_status=response.status_code, response_at=datetime.now(UTC).isoformat(),
                               response_after_measurement_s=round(finished - start, 6))
        return response, observation

    async def observe_after(http, control, first_phase, identity, acknowledgement, method, path, authorization):
        async def request(number, time_limit):
            phase = first_phase if number == 1 else f"{first_phase}_attempt_{number}"
            return await timed_control(http, phase, method, path, authorization, time_limit=time_limit)

        control_observations[control] = await observe_authorization(control, identity, acknowledgement, request)

    async def revoke_and_observe(http, control, tenant, credentials, credential):
        _, acknowledgement = await timed_control(http, control, "DELETE", credentials + "/" + credential["id"],
                                                 auth(tenant.owner))
        phase = "first_use_after_revoke_response" if control == "revoke" else "first_use_after_preissued_revoke_response"
        await observe_after(http, control, phase, {"tenant": tenant.id, "credential_id": credential["id"]},
                            acknowledgement, "GET", "/v1/me", auth(credential["token"]))

    async def lockdown_cancel(http, targets):
        cancelled, locked = control_actions
        owner = auth(controller.owner)
        agent = auth(controller.agent_token)
        cancel_path = f"{ACTIONS}/{cancelled['action_id']}"
        targets["cancel"] = (controller.id, cancelled["action_id"])
        _, cancelled_request = await timed_control(http, "cancel", "POST", cancel_path + "/cancel", owner)
        await observe_after(http, "cancel", "first_use_after_cancel_response", cancelled, cancelled_request,
                            "POST", cancel_path + "/execute", agent)
        targets["lockdown"] = (controller.id, controller.id)
        _, locked_request = await timed_control(http, "lockdown", "PUT", "/v1/security/lockdown", owner,
                                                json={"enabled": True, "reason": "owned degradation probe"})
        await observe_after(http, "lockdown", "first_use_after_lockdown_response", locked, locked_request,
                            "POST", f"{ACTIONS}/{locked['action_id']}/execute", agent)

    def inspect_control_effects():
        if not METRICS_DSN:
            return
        with psycopg.connect(METRICS_DSN, autocommit=True, row_factory=dict_row) as conn:
            for control in ("cancel", "lockdown"):
                if control not in control_observations:
                    continue
                observation = control_observations[control]
                row = conn.execute("""
                    SELECT a.state, a.dispatched_at IS NOT NULL AS dispatch_marker,
                           EXISTS (SELECT 1 FROM syndra_enterprise.action_reconciliation_outbox o
                                   WHERE o.tenant_id=a.tenant_id AND o.action_id=a.id) AS reconciliation_marker,
                           EXISTS (SELECT 1 FROM syndra_enterprise.verification_counters c
                                   WHERE c.tenant_id=a.tenant_id AND c.resource=a.resource) AS counter_present,
                           (SELECT count(*) FROM syndra_enterprise.verification_counter_history h
                            WHERE h.tenant_id=a.tenant_id AND h.resource=a.resource) AS counter_history_rows
                    FROM syndra_enterprise.actions a
                    WHERE a.tenant_id=%(tenant)s AND a.id=%(action_id)s AND a.resource=%(resource)s
                """, observation["identity"]).fetchone()
                if row is not None:
                    action_state = row.pop("state")
                    found = any(row[key] for key in ("dispatch_marker", "reconciliation_marker", "counter_present",
                                                     "counter_history_rows"))
                    observation["effect"] = {**row, "state": "forbidden_dispatch_or_effect" if found else
                                             "no_dispatch_or_effect", "action_state": action_state,
                                             "observed_at": datetime.now(UTC).isoformat()}

    async def request_started(request: httpx.Request):
        request.extensions["fixture_start"] = time.monotonic()
        if "X-Syndra-Bench-Id" not in request.headers:
            request.headers["X-Syndra-Bench-Id"] = uuid4().hex
            ids = steps.get()
            if ids is not None:
                if len(ids) >= 21:  # workflow POST and at most 20 status polls
                    raise RuntimeError("Request step diagnostic limit exceeded")
                ids.append(request.headers["X-Syndra-Bench-Id"])

    async def response_started(response: httpx.Response):
        if start <= response.request.extensions["fixture_start"] < end:
            elapsed_ms = round((time.monotonic() - response.request.extensions["fixture_start"]) * 1000)
            lane = "probe" if response.request.headers["X-Syndra-Bench-Id"] in {
                item["request_id"] for item in control_timings.values()
            } else "workload"
            client_headers[lane][min(60_000, elapsed_ms)] += 1

    async def worker_recovery():
        if not soak:
            return
        await asyncio.sleep(warmup_seconds + 150)
        workers = sorted((await asyncio.to_thread(compose, "ps", "--status", "running", "-q", "worker")).splitlines())
        if len(workers) != 2 or not all(re.fullmatch(r"[0-9a-f]{12,64}", item) for item in workers):
            raise RuntimeError("Expected two owned worker replicas")
        await asyncio.to_thread(command, "docker", "stop", "-t", "1", workers[0])
        sampler.outage = workers[0]
        events.append({"peer": "worker", "event": "stopped", "elapsed_seconds": round(time.monotonic() - start, 3)})
        try:
            await asyncio.sleep(45)
        finally:
            await asyncio.to_thread(command, "docker", "start", workers[0])
        sampler.outage = None
        events.append({"peer": "worker", "event": "started", "elapsed_seconds": round(time.monotonic() - start, 3)})

    async def renew_credentials():
        while not deadline.is_set():
            try:
                await asyncio.wait_for(deadline.wait(), timeout=240 if soak else 1500)
            except TimeoutError:
                try:
                    renewal = await measure_renewal(tenants, "bootstrap", sampler)
                    if soak:
                        events.append({"event": "renewed_credentials", "elapsed_seconds": round(time.monotonic() - start, 3),
                                       **renewal})
                except (ValueError, subprocess.SubprocessError, httpx.HTTPError) as exc:
                    failures.append("credential_refresh:" + type(exc).__name__)

    def terminal(tenant: Tenant, kind: str, outcome: str, tick: float, finished: float,
                 unresolved: bool = False, delay: int | None = None,
                 ids: list[str] | None = None) -> None:
        bucket = (tenant.id, kind)
        outcomes[bucket][outcome] += 1
        latency = max(0, round((finished - tick) * 1000))
        if diagnostics:
            if len(offers) >= 60_000:
                raise ValueError("Offer diagnostic limit exceeded")
            if METRICS_DSN:
                request_steps.append(ids or [])
            tick_us = round((tick - start) * 1_000_000)
            offers.append([min(tick_us, duration * 1_000_000 - 1), tenant.id, kind, outcome, latency, unresolved, delay])
        bounded_latency = min(60_000, latency)
        if outcome in {"ok", "expected_policy_denial"}:
            histograms[bucket][bounded_latency] += 1
            counts = accounting[bucket]
            counts["correctly_completed"] += 1
            counts["completed_within_deadline"] += int(latency <= target_deadline_ms)
            counts["completed_within_window"] += int(finished <= end)
            if kind.startswith("policy_"):
                counts["governance_completions"] += 1
            elif kind == "counter_approve_and_verify":
                counts["verified_business_writes"] += 1
        else:
            unsuccessful[outcome][bounded_latency] += 1
            if outcome in SERVER_REFUSALS:
                refused_by_segment[bucket][bounded_latency] += 1

    async def exercise(http: httpx.AsyncClient, tenant: Tenant, index: int, kind: str, tick: float, measured: bool):
        bucket = (tenant.id, kind)
        counts = accounting[bucket]
        attempted = Attempt()
        if kind == "workflow_execute":
            if journal is None:
                raise ValueError("Workflow journeys require private evidence")
            journal.reserve()
            started_ns = time.time_ns()
        ids = [] if measured and diagnostics and METRICS_DSN else None
        token = steps.set(ids) if ids is not None else None
        if measured:
            counts["launched"] += 1
            delay = max(0, round((time.monotonic() - tick) * 1000))
            schedule_histograms[bucket][min(60_000, delay)] += 1
        outcome = "workflow_interrupted"
        try:
            async with asyncio.timeout(25):
                await journey(http, tenant, kind, index, attempted)
            outcome = "expected_policy_denial" if kind == "policy_denied" else "ok"
        except Classification as exc:
            outcome = str(exc)
        except TimeoutError:
            outcome = "journey_timeout"
        except httpx.RequestError as exc:
            outcome = "transport_" + type(exc).__name__
        except (ValueError, TypeError, KeyError):
            outcome = "invalid_response"
        finally:
            finished = time.monotonic()
            if token is not None:
                steps.reset(token)
            if attempted.workflow is not None:
                journal.record(
                    attempted.workflow, measured=measured, scheduled_us=round((tick - start) * 1_000_000),
                    started_ns=started_ns, outcome=outcome, latency_ms=max(0, round((finished - tick) * 1000)),
                    offer_index=len(offers) if measured and diagnostics else None,
                )
        if measured:
            counts["confirmed_admission"] += int(attempted.admitted)
            counts["unresolved_write_at_driver_end"] += int(attempted.write_unresolved)
            terminal(tenant, kind, outcome, tick, finished, attempted.write_unresolved, delay, ids)
        if outcome == "ok" and kind == "mcp:load-west" and recovered.is_set():
            recovered.clear()
            events.append({"peer": "load-west", "event": "first_success_after_restart",
                           "elapsed_seconds": round(time.monotonic() - start, 3)})

    async def drive(http: httpx.AsyncClient, index: int):
        operation = index
        while (tick := time.monotonic()) < end:
            kind = mix[operation % len(mix)]
            tenant = tenants[index % len(tenants)]
            measured = tick >= start
            if measured:
                accounting[tenant.id, kind].update(("offered", "scheduled"))
            await exercise(http, tenant, index, kind, tick, measured)
            operation += 1
            await asyncio.sleep(max(0, min(think_seconds, end - time.monotonic())))

    async def offer(http: httpx.AsyncClient, rate: int):
        in_flight: set[asyncio.Task] = set()
        async with asyncio.TaskGroup() as group:
            for index in range((warmup_seconds + duration) * rate):
                scheduled = warmup_start + (index / rate)
                measured = index >= warmup_seconds * rate
                await asyncio.sleep(max(0, scheduled - time.monotonic()))
                if profile == "pressure":
                    noisy = index % 4 != 3
                    tenant, kind = (tenants[0], "mcp:load-east") if noisy else (tenants[1], mix[(index // 4) % len(mix)])
                elif profile == "degradation":
                    slot = index % 16
                    tenant = tenants[0] if slot < 10 else tenants[1 if slot < 13 else 2]
                    sequence = ("mcp:load-east", "mcp:load-east", "mcp:load-west",
                                "counter_approve_and_verify", "workflow_execute", "security_read")
                    kind = "mcp:load-east" if slot < 10 else sequence[(index // 16 + slot) % len(sequence)]
                    if tenant is tenants[2] and kind == "mcp:load-east":
                        kind = "mcp:load-west"
                else:
                    tenant = tenants[index % len(tenants)]
                    kind = mix[(index // len(tenants)) % len(mix)]
                counts = accounting[tenant.id, kind]
                if measured:
                    counts["offered"] += 1
                if (tick := time.monotonic()) >= end:
                    if measured:
                        terminal(tenant, kind, "client_schedule_late", scheduled, tick)
                    continue
                if measured:
                    counts["scheduled"] += 1
                if len(in_flight) >= clients:
                    if measured:
                        terminal(tenant, kind, "client_admission_full", scheduled, tick)
                    continue
                task = group.create_task(exercise(http, tenant, index, kind, scheduled, measured))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)

    save_progress()
    async with httpx.AsyncClient(
        base_url=ORIGIN, trust_env=False, timeout=12,
        limits=httpx.Limits(max_connections=clients, max_keepalive_connections=min(clients, 128)),
        event_hooks={"request": [request_started], "response": [response_started]} if METRICS_DSN else None,
    ) as http:
        if diagnostics and METRICS_DSN:
            tasks.append(asyncio.create_task(asyncio.to_thread(
                observe_database, METRICS_DSN, stop_sampler, start, wait_samples, failures,
            )))
        tasks.extend(asyncio.create_task(item()) for item in (collect, supervise, renew_credentials))
        if soak:
            tasks.append(asyncio.create_task(worker_recovery()))
        tasks.append(asyncio.create_task(revoke_fixture_credential(http)))
        try:
            if arrival_rate is None:
                await asyncio.gather(*(drive(http, index) for index in range(clients)))
            else:
                await offer(http, arrival_rate)
        finally:
            completed_at = time.monotonic()
            deadline.set()
            stop_sampler.set()
            await asyncio.gather(*tasks)
    elapsed = completed_at - start
    try:
        await asyncio.to_thread(inspect_control_effects)
    except psycopg.Error as exc:
        failures.append("control_effect_observation:" + type(exc).__name__)
    for control in ("cancel", "lockdown"):
        if control in control_observations:
            control_observations[control].setdefault("effect", {"state": "not_observed"})
    samples.append({"elapsed_seconds": round(time.monotonic() - start, 3), **await asyncio.to_thread(connection_resources, sampler)})
    if any(job["exit"] != 0 for job in sampler.bootstraps.values()):
        failures.append("bootstrap:unconfirmed_exit")
    counters = sum(outcomes.values(), Counter())
    pipeline = sum(accounting.values(), Counter())
    if pipeline["offered"] != sum(counters.values()):
        raise RuntimeError("Benchmark lost a terminal outcome from its offered workload")
    good = sum(histograms.values(), Counter())
    refused = sum((samples for outcome, samples in unsuccessful.items() if outcome in SERVER_REFUSALS), Counter())
    return {
        "clients": clients, "requested_seconds": duration, "elapsed_seconds": round(elapsed, 3),
        "minimum_client_idle_seconds": think_seconds if arrival_rate is None else None,
        "profile": profile, "operation_sequence": mix, "open_loop_arrivals_per_second": arrival_rate,
        "outcomes": dict(counters), "journeys_per_second": round(sum(counters.values()) / elapsed, 3),
        "diagnostics": {
            "version": 2, "enabled": diagnostics, "database_wait_samples": wait_samples,
            "renewal_calibration": renewals,
            "bootstrap_lifetimes": list(sampler.bootstraps.values()),
            "offer_columns": ["scheduled_us", "tenant", "operation", "outcome", "latency_ms", "unresolved", "delay_ms"],
            "offers": offers, "request_steps": request_steps,
        },
        "measurement": {"warmup_seconds": warmup_seconds, "journey_deadline_ms": target_deadline_ms,
                        "start_epoch_s": start_epoch, "end_epoch_s": start_epoch + duration,
                        "drain_seconds": max(0, round(elapsed - duration, 3)), "histogram_ceiling_ms": 60_000},
        "journey_accounting": dict(pipeline),
        "deadline_goodput_per_second": round(pipeline["completed_within_deadline"] / duration, 3),
        "schedule_delay_percentiles_ms": latency_summary(sum(schedule_histograms.values(), Counter())),
        "successful_journeys_per_second": round(counters["ok"] / elapsed, 3),
        "success_percentiles_ms": latency_summary(good),
        "success_latency_samples": sum(good.values()),
        "refusal_latency_samples": sum(refused.values()),
        "control_timings": control_timings,
        "control_observations": control_observations,
        "client_header_latency": {lane: {"samples": sum(values.values()), "percentiles_ms": latency_summary(values)}
                                  for lane, values in client_headers.items()},
        "refusal_percentiles_ms": latency_summary(refused),
        "unsuccessful_percentiles_ms": {
            outcome: latency_summary(samples)
            for outcome, samples in unsuccessful.items()
        },
        "segments": [
            {"tenant": tenant, "operation": kind, "outcomes": dict(outcomes[(tenant, kind)]),
             "success_percentiles_ms": latency_summary(histograms[(tenant, kind)]),
             "refusal_percentiles_ms": latency_summary(refused_by_segment[(tenant, kind)]),
             "success_latency_samples": sum(histograms[(tenant, kind)].values()),
             "refusal_latency_samples": sum(refused_by_segment[(tenant, kind)].values()),
             "journey_accounting": dict(accounting[(tenant, kind)]),
             "schedule_delay_percentiles_ms": latency_summary(schedule_histograms[(tenant, kind)])}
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
    parser.add_argument("--warmup-seconds", type=int, default=0)
    parser.add_argument("--journey-deadline-ms", type=int, default=4_630)
    parser.add_argument("--profile", choices=PROFILES, default="mixed")
    parser.add_argument("--arrival-rate", type=int, help="Fixed arrivals/s. --clients sets the in-flight limit.")
    parser.add_argument("--interrupt-at", type=int)
    parser.add_argument("--fault-target", choices=("load-west", "api-replica"), default="load-west")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 10 <= args.seconds <= 3600 or not 0 <= args.think_ms <= 10_000:
        parser.error("Use 10 to 3600 seconds and 0 to 10000 milliseconds of client idle time.")
    if not 0 <= args.warmup_seconds <= 300 or not 1 <= args.journey_deadline_ms <= 25_000:
        parser.error("Use 0 to 300 warmup seconds and a 1 to 25000 millisecond journey deadline.")
    if args.arrival_rate is not None and not 1 <= args.arrival_rate <= 500:
        parser.error("Use 1 to 500 arrivals per second for open-loop measurement.")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", DATABASE):
        parser.error("Invalid disposable benchmark database name.")
    if args.profile in ("pressure", "degradation") and (args.arrival_rate is None or args.seconds < 20):
        parser.error("The pressure fixture requires open-loop arrivals and at least twenty measurement seconds.")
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
    revision = labels.get("org.opencontainers.image.revision")
    with WorkflowJournal(args.output, PROJECT, DATABASE, source, revision, image) as journal:
        report = asyncio.run(run(
            args.clients, args.seconds, args.think_ms / 1000, args.interrupt_at, progress,
            profile=args.profile, arrival_rate=args.arrival_rate, warmup_seconds=args.warmup_seconds,
            target_deadline_ms=args.journey_deadline_ms, fault_target=args.fault_target, journal=journal,
        ))
    report["complete"] = True
    report["harness_commit"] = source
    report["service_commit"] = revision
    report["service_image"] = image
    report["api_replicas"] = len(api_ids)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    progress.unlink(missing_ok=True)
    print(json.dumps({k: v for k, v in report.items() if k not in {"segments", "samples", "diagnostics"}}, indent=2, sort_keys=True))
    if any(observation["authorization"]["state"] == "failed"
           or observation.get("effect", {}).get("state") == "forbidden_dispatch_or_effect"
           for observation in report["control_observations"].values()):
        parser.exit(1, "A controlled operation obtained forbidden authorization or dispatch. See the saved report.\n")


if __name__ == "__main__":
    main()
