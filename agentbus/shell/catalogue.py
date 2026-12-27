"""Common surface for command completion, documentation and execution."""

from dataclasses import dataclass
from typing import Literal

from agentbus.cli import command_descriptions


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    arguments: str = ""
    operation: str = ""
    capability: str = "session"
    scope: Literal["session", "local", "enterprise"] = "session"
    risk: Literal["read", "write", "external", "handoff"] = "read"
    result: str = "text"
    progress: bool = False
    modes: tuple[str, ...] = ("plain", "screen")

    @property
    def usage(self) -> str:
        return f"{self.name} {self.arguments}".strip()


RUN_READS = {
    "tasks": "Inspect the recorded plan and task states",
    "approvals": "Review current requests and decision revisions",
    "usage": "Measured provider usage",
    "report": "Verification, final review and recovery evidence",
    "worktrees": "Inspect owned worktrees",
    "scheduler": "Workers, dependencies and scheduling",
    "changes": "Review files and generated counts",
    "diff": "Display the candidate patch",
    "trace": "Trace capture status and identity",
    "verify_trace": "Check trace integrity",
    "provenance": "Source, provider and tool bindings",
    "replayability": "Explain replay eligibility",
    "invocations": "Inspect tool activity and outcomes",
    "audit": "Inspect the tool audit trail",
}
INDEX = {
    "index_build": "",
    "index_attach": "",
    "index_status": "",
    "index_verify": "",
    "index_cancel": "",
    "index_update": "",
    "index_repair": "",
    "search": "QUERY",
    "symbol": "ID",
    "dependencies": "ID",
    "dependents": "ID",
    "impact": "SUBJECT",
    "tests_for": "SUBJECT",
    "context_plan": "TASK",
}
REMOTE = [
    "agents",
    "policies",
    "actions",
    "agent",
    "action",
    "receipt",
    "workflows",
    "workflow",
    "definitions",
    "connectors",
    "gateway",
    "budgets",
    "usage",
    "audit",
    "siem",
    "incidents",
    "alerts",
    "billing",
    "lockdown",
    "observability",
    "evidence",
]


def _commands():
    for name, description, args in (
        ("help", "Find an operation or show its contract", "[FILTER]"),
        ("history", "Search session command names", "[FILTER]"),
        ("about", "Inspect installation and environment", ""),
        ("page", "Read a numbered page of the previous result", "NUMBER"),
        ("reconnect", "Reauthenticate and reconcile state", ""),
        ("detach", "Leave the connection without cancelling work", ""),
        ("quit", "Close the client and leave durable work intact", ""),
    ):
        yield Command(name, description, args, name)
    yield Command(
        "os",
        "Enter an unrestricted human OS shell; exit to return",
        "",
        "suspend",
        "interactive",
        "session",
        "handoff",
        "exit code",
    )
    for name, description in RUN_READS.items():
        yield Command(
            name.replace("_", "-"),
            description,
            "[AFTER]"
            if name in {"audit", "invocations", "replayability"}
            else "[PATH]"
            if name == "diff"
            else "",
            name,
            "run",
            "local",
            result="record",
        )
    for name, args in INDEX.items():
        risk = (
            "write"
            if name in {"index_build", "index_cancel", "index_update", "index_repair"}
            else "read"
        )
        yield Command(
            name.replace("_", "-"),
            name.replace("_", " ").capitalize() + " in the selected repository",
            args,
            name,
            "index",
            "local",
            risk,
            "index record",
            True,
        )
    for name, args, description, risk in (
        (
            "trust",
            "",
            "Trust this workspace and start an authenticated daemon",
            "write",
        ),
        (
            "attach",
            "",
            "Trust this workspace and authenticate to its active private daemon",
            "write",
        ),
        ("revoke-attach", "", "Retire the owner's private terminal handoff", "write"),
        (
            "options",
            "[JSON]",
            "Inspect or replace task routing, budget and workflow options",
            "read",
        ),
        ("studio", "", "Request a local Studio browser session", "write"),
        ("send", "TASK", "Review a new task for submission", "write"),
        ("resolve", "", "Reconcile an uncertain submission without dispatch", "read"),
        ("runs", "[SEARCH]", "Search runs in this workspace", "read"),
        ("more", "", "Fetch the next run page", "read"),
        ("open", "RUN", "Select a run and follow its timeline", "read"),
        ("timeline", "", "Refresh active run, cursor and recent events", "read"),
        ("generated", "", "Inspect classified generated files", "read"),
        ("cancel", "REASON", "Request cooperative cancellation; edits remain", "write"),
        ("resume", "", "Request authorized durable recovery", "write"),
        ("approve", "ID REASON", "Approve a specific request revision", "write"),
        ("reject", "ID REASON", "Reject a specific request revision", "write"),
        ("replay", "", "Create a providerless offline replay", "write"),
        ("compare", "OTHER", "Compare selected and other trace", "read"),
        ("invocation", "ID", "Inspect a specific managed invocation", "read"),
        ("verification", "", "Inspect recorded final verification facts", "read"),
        (
            "export-trace",
            "NEW_PATH",
            "Export an evidence archive without source",
            "write",
        ),
        (
            "import-trace",
            "PATH",
            "Import an evidence archive without replay or source consent",
            "write",
        ),
        (
            "providers",
            "",
            "Inspect configuration without checking live services",
            "read",
        ),
        (
            "check",
            "PROVIDER",
            "Explicit provider probe; Azure may incur cost",
            "external",
        ),
        ("tools", "", "List governed tools", "read"),
        ("policy", "", "Inspect the active tool policy", "read"),
        ("mcp-servers", "", "Configured MCP servers; MCP Tasks disabled", "read"),
        ("doctor", "", "Run workspace diagnostics", "read"),
        ("shutdown", "", "Request shutdown of this owned daemon when idle", "write"),
    ):
        yield Command(
            name,
            description,
            args,
            name.replace("-", "_"),
            "control",
            "local",
            risk,
            "control record",
            name in {"send", "open", "timeline", "replay", "resume"},
        )
    for op in REMOTE:
        args = "ID" if op in {"agent", "action", "receipt", "workflow"} else ""
        if op in {"agents", "actions", "policies", "audit", "workflows", "definitions"}:
            args = "[OFFSET]"
        yield Command(
            "org-" + op,
            "Inspect Enterprise " + op,
            args,
            op,
            "human",
            "enterprise",
            risk="external" if op == "evidence" else "read",
            result="record",
        )
    for op in ("approve", "reject", "freeze", "unfreeze"):
        yield Command(
            "org-" + op,
            "Review Enterprise " + op,
            "ID REASON" if op in {"approve", "reject"} else "REASON",
            op,
            "human",
            "enterprise",
            "external",
            "decision",
        )
    # Run/approval mutations always use authenticated native operations.
    for root, description in command_descriptions().items():
        if root not in {
            "shell",
            "run",
            "approve",
            "reject",
            "resume",
            "serve",
            "studio",
        }:
            yield Command(
                "cli " + root,
                description,
                "[ARGS...]",
                root,
                "installed CLI",
                "local",
                "handoff",
                "exit code",
            )
    yield Command(
        "enterprise-cli",
        "Local operator module using independent process configuration",
        "COMMAND [ARGS...]",
        "agentbus.enterprise",
        "installed CLI",
        "local",
        "handoff",
        "exit code",
    )


COMMANDS = tuple(_commands())
BY_NAME = {item.name: item for item in COMMANDS}


def parse(line: str) -> tuple[Command, str]:
    name, _, rest = line.strip().partition(" ")
    if name == "cli":
        part, _, rest = rest.lstrip().partition(" ")
        name += " " + part
    if name not in BY_NAME:
        raise ValueError("Unknown command. Use help to search.")
    return BY_NAME[name], rest.strip()


def dashboard_read(line: str) -> bool:
    # Only pure dashboard queries. Resolution, connection changes, history
    # paging and preparation of consequential actions stay serialized.
    name = line.strip().partition(" ")[0]
    item = BY_NAME.get(name)
    return bool(
        item
        and item.risk == "read"
        and (
            item.capability in {"run", "index"}
            or name
            in {
                "timeline",
                "runs",
                "more",
                "verification",
                "invocation",
                "generated",
                "doctor",
                "tools",
                "policy",
                "providers",
                "mcp-servers",
                "open",
            }
            or name.startswith("org-")
        )
    )
