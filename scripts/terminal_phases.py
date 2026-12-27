"""Bounded synthetic diagnostics for installed local snapshots. No URLs, SQL or bodies."""

from __future__ import annotations

import atexit
import contextlib
import functools
import http.client
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch


class Samples:
    def __init__(self):
        self.rows = []
        self.overflow = False

    @contextlib.contextmanager
    def phase(self, label):
        start = time.perf_counter_ns()
        cpu = time.thread_time_ns()
        try:
            yield
        finally:
            end = time.perf_counter_ns()
            if len(self.rows) < 80000:
                self.rows.append(
                    (
                        label,
                        start,
                        end,
                        time.thread_time_ns() - cpu,
                        threading.get_ident(),
                    )
                )
            else:
                self.overflow = True

    def observe(self, stack, obj, method, label):
        original = getattr(obj, method)

        @functools.wraps(original)
        def measured(*args, **kwargs):
            with self.phase(label):
                return original(*args, **kwargs)

        stack.enter_context(patch.object(obj, method, measured))

    def write(self, path):
        with Path(path).open("x", encoding="utf-8") as f:
            json.dump(
                {
                    "columns": [
                        "phase",
                        "start_ns",
                        "end_ns",
                        "thread_cpu_ns",
                        "thread",
                    ],
                    "overflow": self.overflow,
                    "rows": self.rows,
                },
                f,
            )


def server(destination):
    from agentbus.control.services import ControlQueryService
    from agentbus.execution.state_store import StateStore

    samples = Samples()
    stack = contextlib.ExitStack()
    atexit.register(samples.write, destination)
    for cls, methods in [
        (ControlQueryService, ("get_run", "run_summary", "approvals")),
        (
            StateStore,
            (
                "list_all_events",
                "list_events",
                "latest_approval",
                "list_tool_approvals",
                "list_tasks",
                "get_cancellation_state",
            ),
        ),
    ]:
        for name in methods:
            samples.observe(stack, cls, name, "query." + name)

    class Connection(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            with samples.phase("sqlite.execute"):
                try:
                    return super().execute(*args, **kwargs)
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", 0) & 255 in (
                        sqlite3.SQLITE_BUSY,
                        sqlite3.SQLITE_LOCKED,
                    ):
                        with samples.phase("sqlite.busy"):
                            raise
                    raise

    connect = sqlite3.connect

    def measured(*args, **kwargs):
        if len(args) < 6:
            kwargs.setdefault("factory", Connection)
        with samples.phase("sqlite.connect"):
            return connect(*args, **kwargs)

    stack.enter_context(patch.object(sqlite3, "connect", measured))
    samples.observe(stack, Connection, "close", "sqlite.close")


@contextlib.contextmanager
def instrumentation(folder):
    from agentbus.shell import clients, events
    from agentbus.shell.continuity import Handoff

    samples = Samples()
    popen = subprocess.Popen
    calls = []

    def launch(args, *rest, **kwargs):
        if (
            isinstance(args, list)
            and args[:3] == [sys.executable, "-I", "-c"]
            and "from agentbus.shell.handshake import _child" in args[3]
        ):
            if calls:
                raise RuntimeError("Multiple servers")
            calls.append(True)
            args = args.copy()
            code = f"import runpy; runpy.run_path({str(Path(__file__).resolve())!r})['server']({str(folder / 'server.json')!r}); "
            args[3] = args[3].replace(
                "from agentbus.shell.handshake import _child",
                code + "from agentbus.shell.handshake import _child",
            )
        return popen(args, *rest, **kwargs)

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(subprocess, "Popen", launch))
        for obj, method, label in [
            (clients, "check_owner", "owner"),
            (clients, "process_matches", "attached_owner"),
            (Handoff, "credential", "handoff"),
            (clients.LocalClient, "snapshot", "page"),
            (clients.LocalClient, "run", "run"),
            (clients.LocalClient, "approvals", "approvals"),
            (http.client.HTTPConnection, "connect", "connection"),
            (http.client.HTTPConnection, "request", "send"),
            (http.client.HTTPConnection, "getresponse", "headers"),
            (http.client.HTTPResponse, "read", "json_body"),
            (events.Cursor, "_load", "anchor_load"),
            (events.Cursor, "page", "anchor_and_events"),
            (events, "_digest", "digest"),
            (events, "_read", "sse"),
            (events.Cursor, "save", "persist"),
        ]:
            samples.observe(stack, obj, method, label)
        original = http.client.HTTPResponse.readline

        def readline(response, *args, **kwargs):
            with samples.phase("sse_line"):
                return original(response, *args, **kwargs)

        stack.enter_context(
            patch.object(http.client.HTTPResponse, "readline", readline)
        )
        try:
            yield
        finally:
            samples.write(folder / "client.json")
    if len(calls) != 1 or not (folder / "server.json").exists():
        raise RuntimeError("Missing server telemetry")


def main():
    import argparse
    import asyncio
    import importlib.metadata

    import agentbus

    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--wheel-sha256", required=True)
    parser.add_argument("--instrument", action="store_true")
    parser.add_argument("--events", type=int, choices=(600, 6000), default=6000)
    args = parser.parse_args()
    dist = importlib.metadata.distribution("syndra")
    origin = json.loads(dist.read_text("direct_url.json"))
    if (
        not Path(agentbus.__file__).is_relative_to(sys.prefix)
        or origin["archive_info"]["hashes"]["sha256"] != args.wheel_sha256
    ):
        raise RuntimeError("Installed wheel mismatch")
    folder = args.output.resolve()
    folder.mkdir()
    harness = runpy.run_path(str(Path(__file__).with_name("terminal_traffic.py")))
    report = {
        "wheel": args.wheel_sha256,
        "count": args.events,
        "instrument": args.instrument,
    }
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(HOME=home, USERPROFILE=home)
        try:
            with (
                instrumentation(folder) if args.instrument else contextlib.nullcontext()
            ):
                asyncio.run(
                    harness["exercise"](Path(home) / "traffic", report, args.events)
                )
        finally:
            with (folder / "traffic.json").open("x") as f:
                json.dump(report, f)
    if not report["ordered"] or len(report["consumer"]) != args.events:
        raise RuntimeError("Incomplete sequence")


if __name__ == "__main__":
    main()
