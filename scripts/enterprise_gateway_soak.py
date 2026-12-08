"""Drive a bounded, scheduled workload against the disposable Compose MCP reader."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import subprocess
import time

import httpx

from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION
from agentbus.enterprise.sdk import ControlPlaneClient

from .enterprise_preview_acceptance import ORIGIN, ROOT, bootstrap, classify_latency


async def steady(token: str, duration: int, rate: float) -> dict:
    headers = {
        "authorization": f"Bearer {token}", "accept": "application/json, text/event-stream",
        "mcp-protocol-version": VERSION, "mcp-method": "tools/call", "mcp-name": "read_status",
    }
    events: list[tuple[str, float]] = []
    pending: set[asyncio.Task] = set()

    async with httpx.AsyncClient(
        base_url=ORIGIN, timeout=15, trust_env=False,
        limits=httpx.Limits(max_connections=12, max_keepalive_connections=12),
    ) as session:
        async def dispatch(index):
            started = time.perf_counter()
            try:
                response = await session.post("/v1/mcp/preview-peer", headers=headers, json={
                    "jsonrpc": "2.0", "method": "tools/call", "id": index,
                    "params": {"name": "read_status", "arguments": {}, "_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}},
                })
                status = str(response.status_code)
                if response.is_success:
                    body = response.json()
                    result = body.get("result") if isinstance(body, dict) else None
                    if not isinstance(result, dict) or result.get("structuredContent") != {"status": "ready"}:
                        status = "invalid_result"
            except httpx.HTTPError:
                status = "transport_error"
            except ValueError:
                status = "invalid_result"
            events.append((status, time.perf_counter() - started))

        started = time.perf_counter()
        scheduled = int(duration * rate)
        for index in range(scheduled):
            await asyncio.sleep(max(0, started + index / rate - time.perf_counter()))
            if len(pending) >= 24:
                events.append(("client_admission_dropped", 0.0))
                continue
            task = asyncio.create_task(dispatch(index))
            pending.add(task)
            task.add_done_callback(pending.discard)
        if pending:
            await asyncio.gather(*pending)
    elapsed = time.perf_counter() - started
    statuses = Counter(status for status, _ in events)
    return {
        "scheduled_requests": scheduled, "duration_seconds": duration, "target_requests_per_second": rate,
        "elapsed_seconds": round(elapsed, 3), "accounted_requests": len(events),
        "observed_status_counts": dict(statuses),
        "successful_requests_per_second": round(statuses["200"] / elapsed, 3),
        "successful_latency": classify_latency([latency for status, latency in events if status == "200"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--rate", type=float, default=1.5)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if not 10 <= args.seconds <= 3600 or not 0.5 <= args.rate <= 20:
        parser.error("Select a duration of 10–3600 seconds and a rate of 0.5–20 requests per second")
    source = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=ROOT, text=True).strip()
    owner = ControlPlaneClient(ORIGIN, bootstrap("preview-alpha", "alpha-owner"))
    agent = owner.register_agent("Sustained gateway qualification", capabilities=["tools/call"])
    credential = owner.issue_agent_credential(agent["id"])["token"]
    evidence = asyncio.run(steady(credential, args.seconds, args.rate))
    evidence["source_commit"] = source
    args.output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(evidence, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
