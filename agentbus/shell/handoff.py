"""Explicit human operations, independent of the agent's managed tools."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

from agentbus.sandbox.output import BoundedProcessOutput
from agentbus.sandbox.process_tree import ManagedProcessTree
from agentbus.tools.protocol import ToolOutputStream, ToolResourceBudget

from .catalogue import Command
from .display import visible


def arguments(command: Command, raw: str) -> list[str]:
    try:
        args = json.loads(raw) if raw.startswith("[") else shlex.split(raw)
    except ValueError:
        raise ValueError("Use quoted arguments or a JSON array of strings.") from None
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("Expected a list of string arguments.")
    if any(
        visible(a, multiline=False) != a
        or re.search(
            r"(?i)(?:^--.*(?:key|password|secret|bearer|token|credential|dsn)|^https?://[^/]*@)",
            a,
        )
        and a != "--without-token"
        for a in args
    ):
        raise ValueError(
            "Do not supply credentials or control characters in arguments."
        )
    module = "syndra.cli"
    if command.name == "enterprise-cli":
        module = command.operation
        if "bootstrap" in args and "--without-token" not in args:
            raise ValueError(
                "Use --without-token. Issue credentials outside this client."
            )
    else:
        args.insert(0, command.operation)
    return [sys.executable, "-I", "-X", "utf8=1", "-m", module, *args]


def execute(argv: list[str], root: Path, stop: threading.Event) -> str:
    # This is the operator's installed CLI, with its own login/configuration.
    # It never receives a control-plane or interactive Enterprise session token.
    budget = ToolResourceBudget(wall_clock_seconds=900, child_processes=32)
    capture = BoundedProcessOutput(budget)
    errors = threading.Event()

    def drain(stream):
        try:
            while data := stream.read(8192):
                capture.consume(ToolOutputStream.STDOUT, data)
        except (OSError, ValueError, TypeError, RuntimeError):
            errors.set()

    with subprocess.Popen(
        argv,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **ManagedProcessTree.launch_options(),
    ) as process:
        tree = ManagedProcessTree.attach(process, budget)
        reader = threading.Thread(target=drain, args=(process.stdout,), daemon=True)
        reader.start()
        try:
            import time

            deadline = time.monotonic() + budget.wall_clock_seconds
            while process.poll() is None:
                if stop.wait(0.1) or time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Handoff interrupted or timed out; check retained effects."
                    )
        finally:
            if process.poll() is None:
                tree.terminate(grace_seconds=1)
            tree.close()
            reader.join(2)
        if reader.is_alive() or errors.is_set():
            raise RuntimeError("Incomplete handoff output. Check retained effects.")
        result = capture.finalize()
        detail = " (truncated)" if result.stdout_truncated else ""
        status = "Completed" if process.returncode == 0 else "Failed"
        return f"{status} · exit {process.returncode}{detail}\n{visible(result.stdout)}"


def human(root: Path) -> str:
    if sys.platform == "win32":
        program = os.path.join(
            os.environ["SystemRoot"],
            "System32",
            "WindowsPowerShell",
            "v1.0",
            "powershell.exe",
        )
    else:
        import pwd

        program = pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    if not os.path.isabs(program) or not Path(program).is_file():
        raise ValueError("No installed login shell found.")
    print(
        "HUMAN OS SHELL · unrestricted and unverified · exit to return to Syndra",
        flush=True,
    )
    return f"Returned from human shell · exit {subprocess.call([program], cwd=root)}"
