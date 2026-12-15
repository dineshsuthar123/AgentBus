"""Enumerate public operations without starting a daemon or opening a database."""

from __future__ import annotations

import argparse
import ast
import dataclasses
import inspect
import json
import re
from pathlib import Path
from unittest.mock import patch

from .requirements import ASSERTIONS, operation

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ("native",)
SERVER = ("self-hosted", "saas")
LOCAL = "Workspace owner, local policy and exact approvals"
REMOTE = "Tenant-scoped identity, role, policy and exact approvals"


class _ParserCaptured(Exception):
    pass


def _cli():
    from agentbus import cli

    # Intercept before argument dispatch. Commands build their own parsers lazily.
    for name in cli.COMMANDS:

        def capture(parser, *args, **kwargs):
            frame = inspect.currentframe().f_back
            origin = f"{frame.f_globals['__name__']}:{frame.f_code.co_name}"
            raise _ParserCaptured(parser, origin)

        with patch.object(argparse.ArgumentParser, "parse_args", capture):
            try:
                cli.main([name, "--help"])
            except _ParserCaptured as exc:
                parser, origin = exc.args
            else:
                raise ValueError(f"Could not inspect {name}")
        yield from _children(parser, f"syndra {name}", origin)


def _children(parser, prefix, origin):
    yield prefix, origin
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for key, child in action.choices.items():
                yield from _children(child, f"{prefix} {key}", origin)


def _enterprise_cli():
    module = "agentbus/enterprise/__main__.py"
    # Keep non-Enterprise inventories usable without importing the database driver.
    tree = ast.parse((ROOT / module).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_parser"
        ):
            yield "python -m agentbus.enterprise " + ast.literal_eval(node.args[0])


def _routes():
    for contract, profiles in (("agentbus", NATIVE), ("syndra-enterprise", SERVER)):
        path = ROOT / f"protocol/{contract}-v1.openapi.json"
        schema = json.loads(path.read_bytes())
        for route, methods in schema["paths"].items():
            for verb, spec in methods.items():
                if verb not in {
                    "get",
                    "post",
                    "delete",
                    "put",
                    "patch",
                    "options",
                    "head",
                }:
                    continue
                permission = (
                    REMOTE
                    if profiles == SERVER
                    else "Daemon token or bounded Studio session, " + LOCAL
                )
                if route in {
                    "/health",
                    "/healthz",
                    "/readyz",
                    "/.well-known/agent-card.json",
                }:
                    permission = "Public discovery or health read"
                elif route.startswith("/scim/"):
                    permission = "Scoped provisioning credential"
                yield (
                    profiles,
                    f"{verb.upper()} {route}",
                    spec["operationId"],
                    permission,
                )


def inventory(source, results, gates):
    capabilities = []

    def add(profiles, interface, origin, boundary, tests, **metadata):
        # Test references are pointers for review, never proof of a passing operation.
        applicable = {
            profile: {
                name: results.get(name, "NOT_RUN")
                for name, gate in gates.items()
                if profile in gate["profiles"]
            }
            for profile in profiles
        }
        missing = {
            profile: [name for name, status in evidence.items() if status != "PASS"]
            for profile, evidence in applicable.items()
        }
        capabilities.append(
            {
                **operation(
                    interface,
                    profiles,
                    boundary,
                    metadata.get("catalogue", {}).get("risk"),
                ),
                "interface": interface,
                "implementation": origin,
                "permission": boundary,
                "profiles": list(profiles),
                "revision": source["sha"],
                "tests": sorted(set(tests)),
                "missing": missing,
                "result": {
                    p: decision(states.values()) for p, states in applicable.items()
                },
                **metadata,
            }
        )

    files = sorted((ROOT / "tests").rglob("test_*.py"))
    corpus = {
        f.relative_to(ROOT).as_posix(): f.read_text(encoding="utf-8") for f in files
    }
    cli_tests = {
        "providers": "provider",
        "evaluate": "eval",
        "repair": "customer_repair",
        "resume": "durable",
        "approve": "durable",
        "reject": "durable",
        "show-run": "durable",
        "runs": "durable",
        "run": "durable",
        "doctor": "config",
        "validate": "validation",
        "index": "intelligence",
        "migrate": "migration",
        "daemon": "control",
        "serve": "control",
    }
    for command, origin in _cli():
        words = command.split()[1:]
        pattern = re.compile(
            r"""["']""" + r"""["'],\s*["']""".join(map(re.escape, words)) + r"""["']"""
        )
        refs = [path for path, content in corpus.items() if pattern.search(content)]
        family = (
            "tests/test_"
            + cli_tests.get(words[0], words[0].replace("-", "_"))
            + "_cli.py"
        )
        if family in corpus:
            refs.append(family)
        boundary = {
            "providers": "Local configuration, explicit network checks",
            "evaluate": "Offline by default, explicit live and download opt-in",
            "repair": "Local owner or reviewed connected authority and exact plan",
            "replay": "Offline trace, restricted replay policy",
            "shell": "Authenticated active context and per-operation policy",
        }.get(words[0], LOCAL)
        add(NATIVE, command, origin, boundary, refs)
    for name in _enterprise_cli():
        refs = [
            path
            for path, content in corpus.items()
            if name.split()[-1] in content and "enterprise" in path
        ]
        add(
            SERVER,
            name,
            "agentbus.enterprise.__main__:main",
            "Database operator"
            if not name.endswith("export-openapi")
            else "Schema read",
            refs,
        )
    for profiles, interface, operation_id, permission in _routes():
        route = interface.split(" ", 1)[1]
        prefix = route.partition("{")[0]
        refs = [path for path, text in corpus.items() if prefix in text]
        app = "enterprise" if profiles == SERVER else "control"
        add(
            profiles,
            interface,
            f"agentbus.{app}.app:create_app#{operation_id}",
            permission,
            refs,
        )
    if (ROOT / "agentbus/shell/catalogue.py").exists():
        from agentbus.shell.catalogue import COMMANDS

        for item in COMMANDS:
            spec = dataclasses.asdict(item)
            profiles = (
                SERVER
                if item.scope == "enterprise" or item.name == "enterprise-cli"
                else NATIVE
            )
            add(
                profiles,
                "shell " + item.name,
                f"agentbus.shell.catalogue:{item.operation}",
                f"{item.scope}, {item.risk}",
                [path for path in corpus if "shell" in path],
                catalogue=spec,
            )
    for surface, entry, tests in (
        ("Local Studio", "studio/src/App.tsx", ["studio/src/App.test.tsx"]),
        (
            "VS Code",
            "extensions/vscode/src/extension.ts",
            [
                f.relative_to(ROOT).as_posix()
                for f in (ROOT / "extensions/vscode/src").rglob("*.test.ts")
            ],
        ),
    ):
        add(NATIVE, surface, entry, "Authenticated local daemon, " + LOCAL, tests)
    if len({row["operation_id"] for row in capabilities}) != len(capabilities):
        raise ValueError("Duplicate operation in the interface inventory")
    return {
        "schema_version": "inventory-v2",
        "assertions": ASSERTIONS,
        "source": source,
        "gates": results,
        "capabilities": capabilities,
        "aliases": {
            "agentbus": "syndra",
            "agentbus-eval": "syndra evaluate",
            "syndra-eval": "syndra evaluate",
        },
        "applicability": {
            p: {
                name: results.get(name, "NOT_RUN")
                if p in gate["profiles"]
                else "NOT_APPLICABLE"
                for name, gate in gates.items()
            }
            for p in (*NATIVE, *SERVER)
        },
        "coverage_note": (
            "tests lists discovery pointers only. result is the legacy profile summary. "
            "acceptance requires independently reviewed case evidence for this operation."
        ),
        "profiles": {
            p: decision(
                results.get(name, "NOT_RUN")
                for name, gate in gates.items()
                if p in gate["profiles"]
            )
            for p in (*NATIVE, *SERVER)
        },
        "unsupported": ["Hosted hostile-code execution", "MCP Tasks"],
    }


def decision(statuses):
    values = set(statuses)
    for status in ("FAIL", "BLOCKED", "NOT_RUN"):
        if status in values:
            return status
    return "PASS" if values == {"PASS"} else "BLOCKED"
