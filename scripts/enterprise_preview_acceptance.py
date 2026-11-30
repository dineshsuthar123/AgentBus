"""Qualify the locally owned Compose preview without printing access tokens."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import httpx

from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION
from agentbus.enterprise.runtime.models import digest
from agentbus.enterprise.sdk import ControlPlaneClient, ControlPlaneError, GatewayClient, McpCallError, receipt_integrity

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = (
    "docker", "compose", "--env-file", "deploy/compose/.env", "-f", "deploy/compose/compose.yaml",
    "-f", "deploy/compose/mcp.override.yaml",
)
ORIGIN = "http://127.0.0.1:17880"


def compose(*command: str) -> str:
    result = subprocess.run((*COMPOSE, *command), cwd=ROOT, capture_output=True, text=True, check=True, timeout=120)
    return result.stdout.strip()


def bootstrap(tenant: str, owner: str) -> str:
    output = compose("run", "--rm", "--no-deps", "-T", "migrate", "agentbus.enterprise", "bootstrap",
                     "--tenant", tenant, "--name", tenant, "--principal", owner)
    return json.loads(output)["credential"]["token"]


def sample_resources() -> list[dict]:
    names = compose("ps", "--status", "running", "--format", "{{.Name}}").splitlines()
    if not names:
        return []
    output = subprocess.check_output(("docker", "stats", "--no-stream", "--format", "{{json .}}", *names), text=True, timeout=30)
    return [
        {key: row.get(key) for key in ("Name", "CPUPerc", "MemUsage", "PIDs")}
        for row in (json.loads(line) for line in output.splitlines() if line)
    ]


def classify_latency(samples: list[float]) -> dict:
    ordered = sorted(samples)
    return {
        label: round(ordered[min(len(ordered) - 1, int((len(ordered) - 1) * quantile))] * 1000, 2)
        for label, quantile in (("p50_ms", 0.50), ("p95_ms", 0.95), ("p99_ms", 0.99))
    } if ordered else {}


async def burst(token: str, concurrency: int) -> dict:
    headers = {
        "authorization": f"Bearer {token}", "accept": "application/json, text/event-stream",
        "mcp-protocol-version": VERSION, "mcp-method": "tools/call", "mcp-name": "read_status",
    }
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=min(concurrency, 50))
    async with httpx.AsyncClient(base_url=ORIGIN, timeout=20, limits=limits, trust_env=False) as session:
        async def timed(index: int) -> tuple[str, float]:
            start = time.perf_counter()
            try:
                response = await session.post("/v1/mcp/preview-peer", headers=headers, json={
                    "jsonrpc": "2.0", "method": "tools/call", "id": index,
                    "params": {"name": "read_status", "arguments": {}, "_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}},
                })
                status = str(response.status_code)
            except httpx.HTTPError:
                status = "transport_error"
            return status, time.perf_counter() - start

        start = time.perf_counter()
        samples = await asyncio.gather(*(timed(index) for index in range(concurrency)))
        seconds = time.perf_counter() - start
    statuses = Counter(status for status, _ in samples)
    return {
        "clients": concurrency, "elapsed_seconds": round(seconds, 4), "statuses": dict(statuses),
        "successful_requests_per_second": round(statuses["200"] / seconds, 2),
        "all_responses": classify_latency([latency for _, latency in samples]),
        "successful_responses": classify_latency([latency for status, latency in samples if status == "200"]),
    }


def qualify_restore() -> dict:
    name = "qualification_restore_" + uuid4().hex[:8]
    query = "SELECT id, audit_sequence, audit_digest FROM syndra_enterprise.organizations ORDER BY id"
    start = time.perf_counter()
    before = compose("exec", "-T", "db", "psql", "-U", "syndra_preview_admin", "-d", "syndra", "-A", "-t", "-c", query)
    compose("exec", "-T", "db", "createdb", "-U", "syndra_preview_admin", "-T", "template0", name)
    try:
        compose(
            "exec", "-T", "db", "sh", "-ec",
            'pg_dump -U syndra_preview_admin -d syndra -Fc -f "/tmp/$1.dump" && '
            'pg_restore -U syndra_preview_admin --exit-on-error -d "$1" "/tmp/$1.dump"',
            "backup-restore", name,
        )
        after = compose("exec", "-T", "db", "psql", "-U", "syndra_preview_admin", "-d", name, "-A", "-t", "-c", query)
        assert before and before == after
        return {"matching_organization_audit_heads": len(after.splitlines()), "elapsed_seconds": round(time.perf_counter() - start, 3)}
    finally:
        compose("exec", "-T", "db", "dropdb", "-U", "syndra_preview_admin", "--if-exists", name)
        compose("exec", "-T", "db", "rm", "-f", "--", f"/tmp/{name}.dump")


def service_revision(service: str) -> dict:
    container = compose("ps", "-q", service)
    image = subprocess.check_output(("docker", "inspect", container, "--format", "{{.Image}}"), text=True).strip()
    output = subprocess.check_output(("docker", "image", "inspect", image, "--format", "{{json .Config.Labels}}"), text=True)
    labels = json.loads(output) or {}
    return {"image": image, "revision": labels.get("org.opencontainers.image.revision")}


def run(with_benchmark: bool, with_browser: bool = False, with_restore: bool = False) -> dict:
    owner_token = bootstrap("preview-alpha", "alpha-owner")
    outsider_token = bootstrap("preview-beta", "beta-owner")
    owner = ControlPlaneClient(ORIGIN, owner_token)
    agent = owner.register_agent("Compose acceptance", capabilities=["postgres.counter.set"])
    agent_token = owner.issue_agent_credential(agent["id"])["token"]
    agent_sdk = ControlPlaneClient(ORIGIN, agent_token)
    gateway = GatewayClient(ORIGIN + "/v1/mcp/preview-peer", agent_token)
    key = "qualify-" + uuid4().hex
    with httpx.Client(base_url=ORIGIN, headers={"Authorization": "Bearer " + owner_token}, trust_env=False) as http:
        assert http.get("/readyz").json()["status"] == "ready"
        studio = http.get("/enterprise/")
        assert studio.is_success and studio.headers.get("content-security-policy")
        assert "Syndra" in studio.text
        outsider = http.get(f"/v1/agents/{agent['id']}", headers={"Authorization": "Bearer " + outsider_token})
        assert outsider.status_code == 404
        for _ in range(3 if with_browser else 1):
            try:
                gateway.call_tool("read_status", {})
            except McpCallError as error:
                assert error.status == 403
            else:
                raise AssertionError("The preview must default to deny")
        capability = http.patch(f"/v1/agents/{agent['id']}", json={"capabilities": ["tools/call", "postgres.counter.set"]})
        capability.raise_for_status()
        browser_resource = f"counter:{key}-browser"
        workflow_resource = f"counter:{key}-workflow"
        policy = http.post("/v1/policies", json={"rules": [
            {"name": "Compose read", "effect": "ALLOW", "operation": "tools/call", "resource": "mcp:preview-peer:read_status"},
            {"name": "Compose counter", "effect": "REQUIRE_ADDITIONAL_VERIFICATION", "operation": "postgres.counter.set"},
            {"name": "Browser review", "effect": "REQUIRE_APPROVAL", "operation": "postgres.counter.set",
             "resource": browser_resource, "approval_stages": [{"role": "owner"}]},
            {"name": "Workflow review", "effect": "REQUIRE_APPROVAL", "operation": "postgres.counter.set",
             "resource": workflow_resource, "approval_stages": [{"role": "owner"}]},
        ]})
        policy.raise_for_status()
        assert gateway.call_tool("read_status", {})["structuredContent"] == {"status": "ready"}
        action = agent_sdk.submit(agent["id"], "postgres.counter.set", f"counter:{key}", {"expected_revision": 0, "value": 42}, key)
        assert agent_sdk.execute(action["id"])["verification_state"] == "VERIFIED_SUCCESS"
        assert receipt_integrity(agent_sdk.receipt(action["id"]))
        assert owner.read_counter(key)["value"] == 42
        workflow_id = key + "-counter"
        definition = http.put(f"/v1/runtime/workflow-definitions/{workflow_id}", json={
            "name": "Approved counter workflow", "expected_revision": 0,
            "steps": [{"id": "apply", "kind": "action.counter.execute.v1", "max_attempts": 2}],
        }).raise_for_status().json()
        bound_action = agent_sdk.submit(
            agent["id"], "postgres.counter.set", workflow_resource, {"expected_revision": 0, "value": 46},
            key + "-workflow",
        )
        assert bound_action["state"] == "PENDING_APPROVAL"
        assert owner.decide(bound_action["id"], "approve")["state"] == "READY"
        run = agent_sdk.start_workflow(workflow_id, definition["revision"], key, 2, action_bindings={
            "apply": {"action_id": bound_action["id"], "fingerprint": bound_action["fingerprint"]},
        })
        deadline = time.monotonic() + 20
        while run["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.2)
            run = agent_sdk.inspect_workflow(run["id"])
        assert run["status"] == "succeeded" and run["steps"][0]["result"]["verification_state"] == "VERIFIED_SUCCESS"
        assert receipt_integrity(agent_sdk.receipt(bound_action["id"]))
        assert owner.read_counter(key + "-workflow")["revision"] == 1
        pending = None
        if with_browser:
            pending = agent_sdk.submit(
                agent["id"], "postgres.counter.set", browser_resource,
                {"expected_revision": 0, "value": 43}, key + "-browser",
            )
            assert pending["state"] == "PENDING_APPROVAL"

        document = {"test": "compose", "value": 42}
        job = http.post("/v1/runtime/jobs", json={
            "kind": "digest.verify.v1", "payload": {"document": document, "expected_sha256": digest(document)},
            "idempotency_key": key,
        })
        job.raise_for_status()
        job_id = job.json()["id"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            check = http.get(f"/v1/runtime/jobs/{job_id}")
            check.raise_for_status()
            if check.json()["status"] == "succeeded":
                assert check.json()["result"]["match"]
                break
            time.sleep(0.2)
        else:
            raise AssertionError("Worker did not complete the submitted job")
        assert http.get("/v1/audit/export").json()["integrity_valid"]

    result = {
        "harness_commit": subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=ROOT, text=True).strip(),
        "source_commit": service_revision("api")["revision"],
        "studio": service_revision("studio"),
        "qualified": ["studio asset and CSP", "two organizations", "default denial and an allowed MCP read",
                      "independent PostgreSQL verification", "separate runtime worker", "audit chain",
                      "approved counter action executed and independently verified through a workflow"],
    }
    compose("restart", "api", "worker")
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        try:
            restored = owner.receipt(action["id"])
            assert receipt_integrity(restored)
            break
        except (httpx.HTTPError, ControlPlaneError):
            time.sleep(0.2)
    else:
        raise AssertionError("Stored receipt was not readable after service restart")
    result["qualified"].append("receipt continuity across service restart")
    if with_browser:
        subprocess.run(("node", "studio/scripts/enterprise-smoke.mjs"), cwd=ROOT,
                       env={**os.environ, "SYNDRA_ENTERPRISE_BROWSER_TOKEN": owner_token,
                            "SYNDRA_ENTERPRISE_BROWSER_RESOURCE": browser_resource},
                       check=True, timeout=120)
        assert agent_sdk.inspect(pending["id"])["state"] == "READY"
        assert agent_sdk.execute(pending["id"])["verification_state"] == "VERIFIED_SUCCESS"
        reviewer_id = key + "-approver"
        with httpx.Client(base_url=ORIGIN, headers={"Authorization": "Bearer " + owner_token}, trust_env=False) as http:
            http.post("/v1/members", json={"id": reviewer_id, "role": "approver"}).raise_for_status()
            reviewer = http.post(f"/v1/members/{reviewer_id}/preview-credentials", json={
                "ttl_seconds": 900,
            }).raise_for_status().json()["token"]
        subprocess.run(("node", "studio/scripts/enterprise-workflow-smoke.mjs"), cwd=ROOT,
                       env={**os.environ, "SYNDRA_WORKFLOW_OWNER": owner_token,
                            "SYNDRA_WORKFLOW_REVIEWER": reviewer, "SYNDRA_WORKFLOW_FIXTURE": key},
                       check=True, timeout=120)
        result["qualified"].append("browser sign-in, registry, approval, incident, SIEM download, administration and outcome evidence")
        result["qualified"].append("two browser identities published, ran and reviewed an exact workflow approval")
    if with_restore:
        result["restore"] = qualify_restore()
    if with_benchmark:
        result["gateway_short_bursts"] = [
            asyncio.run(burst(agent_token, count)) for count in (10, 100, 1000)
        ]
        result["resources_idle_after_bursts"] = sample_resources()
        storage = compose(
            "exec", "-T", "db", "psql", "-U", "syndra_preview_admin", "-d", "syndra", "-A", "-t", "-c",
            "select pg_database_size(current_database())",
        )
        if re.fullmatch(r"[0-9]+", storage):
            result["postgres_database_bytes"] = int(storage)
    return result


def main() -> None:
    global COMPOSE

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", action="store_true")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--restore", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compose-override", type=Path, action="append", default=[],
                        help="Apply the same Compose override files used to start the preview")
    args = parser.parse_args()
    COMPOSE = (*COMPOSE, *(value for path in args.compose_override for value in ("-f", str(path.resolve()))))
    result = json.dumps(run(args.benchmark, args.browser, args.restore), indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    print(result, end="")


if __name__ == "__main__":
    main()
