"""Compare equivalent simple policy decisions in native, OPA, and Cedar evaluators."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
from pathlib import Path

from agentbus.enterprise.models import ActionInput, Rule
from agentbus.enterprise.policy import DeterministicPolicy

REGO = """
package bench
default allow := false
allow if {
  input.enabled
  input.operation == "read"
  input.environment == "development"
  input.resource == "topic"
}
"""


def compare(opa: Path, cedar: Path, count: int) -> dict:
    engine = DeterministicPolicy()
    policy = [Rule(name="Read development topic", effect="ALLOW", operation="read",
                   environment="development", resource="topic")]
    agent = {"id": "agent-a", "enabled": True, "environment": "development", "capabilities": ["read"]}
    action = ActionInput(agent_id="agent-a", operation="read", resource="topic", idempotency_key="benchmark")
    assert engine.evaluate(1, policy, {**agent, "enabled": False}, action).effect == "DENY"
    assert engine.evaluate(1, policy, agent, action).effect == "ALLOW"
    for _ in range(1000):
        engine.evaluate(1, policy, agent, action)
    start = time.perf_counter_ns()
    for _ in range(count):
        engine.evaluate(1, policy, agent, action)
    native = (time.perf_counter_ns() - start) / count

    opa = opa.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="syndra-policy-benchmark-") as name:
        folder = Path(name)
        rego = folder / "policy.rego"
        source = folder / "input.json"
        rego.write_text(REGO, encoding="utf-8")

        for enabled, expected in ((False, False), (True, True)):
            source.write_text(json.dumps({**agent, "enabled": enabled, "operation": "read", "resource": "topic"}), encoding="utf-8")
            decision = subprocess.check_output(
                (str(opa), "eval", "-f", "raw", "-d", str(rego), "-i", str(source), "data.bench.allow"), text=True, timeout=30,
            )
            assert json.loads(decision) == expected
        opa_bench = json.loads(subprocess.check_output(
            (str(opa), "bench", "-f", "json", "-d", str(rego), "-i", str(source), "data.bench.allow"),
            text=True, timeout=40,
        ))
    cedar_bench = json.loads(subprocess.check_output(
        ("node", str(Path(__file__).with_name("enterprise_policy_cedar.mjs")), str(cedar.resolve(strict=True)), str(count)),
        text=True, timeout=45,
    ))
    return {
        "scope": "Simple allow and default deny, single hot input, no database or network",
        "native": {"iterations": count, "nanoseconds_per_operation": native},
        "opa": {"version": subprocess.check_output((str(opa), "version"), text=True, timeout=15).splitlines()[0],
                "benchmark": opa_bench},
        "cedar_wasm": cedar_bench,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opa", required=True, type=Path)
    parser.add_argument("--cedar", required=True, type=Path)
    parser.add_argument("--runs", type=int, default=50000)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.runs < 1000:
        parser.error("Use at least 1000 iterations")
    result = json.dumps(compare(args.opa, args.cedar, args.runs), indent=2, sort_keys=True) + "\n"
    args.output.write_text(result, encoding="utf-8")
    print(result, end="")


if __name__ == "__main__":
    main()
