"""Compare a bounded Syndra allow/deny subset with Cedar's independent WASM engine."""
from __future__ import annotations

import argparse
import json
import random
import subprocess
from collections import Counter
from pathlib import Path

from agentbus.enterprise.models import ActionInput, Rule
from agentbus.enterprise.policy import DeterministicPolicy

ACTIONS = ("read", "write")
AGENTS = ("guest", "operator", "service")
PROJECTS = ("support", "billing")
ENVIRONMENTS = ("dev", "prod")
RESOURCES = ("topic:one", "topic:two", "ledger:one", "ledger:two")


def cedar_rule(rule: Rule) -> str:
    value = json.dumps
    principal = f'principal == Agent::{value(rule.agent_id)}' if rule.agent_id else "principal"
    action = f'action == Action::{value(rule.operation)}'
    resource = f'resource == Resource::{value(rule.resource)}' if rule.resource else "resource"
    conditions = [f"context.{field} == {value(getattr(rule, field))}"
                  for field in ("project", "environment") if getattr(rule, field) is not None]
    if rule.resource_prefix is not None:
        conditions.append(f"context.resource like {value(rule.resource_prefix + '*')}")
    predicate = (" when { " + " && ".join(conditions) + " }") if conditions else ""
    effect = "permit" if rule.effect == "ALLOW" else "forbid"
    return f"{effect}({principal}, {action}, {resource}){predicate};"


def generated(seed: int) -> tuple[list[dict], dict]:
    rng = random.Random(seed)
    engine = DeterministicPolicy()
    scenarios = []
    coverage = Counter()
    for version in range(1, 41):
        rules = []
        for index in range(rng.randrange(5, 18)):
            category = rng.choice(("exact", "prefix", "all"))
            rules.append(Rule(
                name=f"fixture-rule-{index}", effect=rng.choice(("ALLOW", "ALLOW", "DENY")),
                operation=rng.choice(ACTIONS), resource=rng.choice(RESOURCES) if category == "exact" else None,
                resource_prefix=rng.choice(("topic:", "ledger:")) if category == "prefix" else None,
                project=rng.choice((*PROJECTS, None)), environment=rng.choice((*ENVIRONMENTS, None)),
                agent_id=rng.choice((*AGENTS, None, None)),
            ))
        rules.extend([
            Rule(name="fixture-overlap-allow", effect="ALLOW", operation="read", resource_prefix="topic:"),
            Rule(name="fixture-overlap-deny", effect="DENY", operation="read", resource="topic:two"),
        ])
        source = "\n".join([
            'forbid(principal, action, resource) unless { context.enabled && context.capability };',
            *(cedar_rule(rule) for rule in rules),
        ])
        cases = []
        for index in range(16):
            agent_id, project, environment = rng.choice(AGENTS), rng.choice(PROJECTS), rng.choice(ENVIRONMENTS)
            operation, resource = rng.choice(ACTIONS), rng.choice(RESOURCES)
            if index in (0, 1):
                operation, resource = "read", RESOURCES[index]
            enabled = index != 2 and (index < 2 or rng.choice((True, True, False)))
            capability = index != 3 and (index < 2 or rng.choice((True, True, False)))
            agent = {"id": agent_id, "enabled": enabled, "project": project, "environment": environment,
                     "capabilities": [operation] if capability else []}
            action = ActionInput(agent_id=agent_id, operation=operation, resource=resource, idempotency_key=f"fixture-{index}")
            decision = engine.evaluate(version, rules, agent, action)
            coverage[decision.effect.lower()] += 1
            if (enabled and capability and "fixture-overlap-allow" in decision.matched
                    and "fixture-overlap-deny" in decision.matched):
                coverage["overlapping_allow_and_deny"] += 1
            cases.append({
                "principal": {"type": "Agent", "id": agent_id},
                "action": {"type": "Action", "id": operation},
                "resource": {"type": "Resource", "id": resource},
                "entities": [],
                "context": {"enabled": enabled, "capability": capability, "project": project,
                            "environment": environment, "resource": resource},
                "expected": decision.effect.lower(),
            })
        scenarios.append({"policy": source, "requests": cases})
    return scenarios, dict(coverage)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cedar", required=True, type=Path)
    parser.add_argument("--seed", default=715, type=int)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    scenarios, coverage = generated(args.seed)
    runner = Path(__file__).with_suffix(".mjs")
    result = subprocess.run(["node", str(runner), str(args.cedar.resolve(strict=True))], input=json.dumps(scenarios),
                            encoding="utf-8", capture_output=True, check=True, timeout=45)
    report = {
        **json.loads(result.stdout), "seed": args.seed, "native_coverage": coverage,
        "scope": "Allow/deny only with exact and prefix resources, operation, project, environment and agent scope.",
    }
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
