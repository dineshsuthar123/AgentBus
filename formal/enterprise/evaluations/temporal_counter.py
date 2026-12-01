"""Compare a disposable Temporal process-loss test with the native runtime's existing gate."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import socket
import sqlite3
import statistics
import subprocess
import sys
import time

from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client
from temporalio.worker import Worker

from workflow_definition import CounterWorkflow


CLI_VERSION = "1.10.1"
SDK_VERSION = "1.37.0"
EVIDENCE = Path(__file__).resolve().parents[3] / (
    "docs/enterprise-readiness/evidence/architecture-formal-correspondence.json"
)
FLOW_ID = "fixture-recovery"


def initialize_target(path: Path) -> None:
    with closing(sqlite3.connect(path)) as database:
        database.executescript(
            """
            CREATE TABLE activity_calls (operation_id TEXT, attempt INTEGER);
            CREATE TABLE counter_effects (operation_id TEXT PRIMARY KEY, counter INTEGER);
            """,
        )


def inspect_target(path: Path, operation_id: str) -> dict:
    with closing(sqlite3.connect(path)) as database:
        attempts = database.execute(
            "SELECT attempt FROM activity_calls WHERE operation_id = ? ORDER BY rowid",
            (operation_id,),
        ).fetchall()
        effect = database.execute(
            "SELECT counter FROM counter_effects WHERE operation_id = ?",
            (operation_id,),
        ).fetchall()
        return {"attempts": [row[0] for row in attempts], "counter_effects": [row[0] for row in effect]}


def make_activity(target: Path, pause_after_commit: bool):
    @activity.defn(name="apply_counter")
    async def apply_counter(operation_id: str) -> int:
        with closing(sqlite3.connect(target)) as database, database:
            database.execute("INSERT INTO activity_calls VALUES (?, ?)", (operation_id, activity.info().attempt))
            database.execute("INSERT OR IGNORE INTO counter_effects VALUES (?, 1)", (operation_id,))
            counter, = database.execute(
                "SELECT counter FROM counter_effects WHERE operation_id = ?", (operation_id,),
            ).fetchone()
        if pause_after_commit:
            await asyncio.Event().wait()
        return counter

    return apply_counter


async def run_worker(address: str, task_queue: str, target: Path, ready: Path, inject_loss: bool) -> None:
    client = await Client.connect(address)
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[CounterWorkflow],
        activities=[make_activity(target, inject_loss)],
    ):
        ready.touch(exist_ok=False)
        await asyncio.Event().wait()


def start_owned(command: list[str], log: Path) -> subprocess.Popen:
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with log.open("wb") as output:
        return subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT, creationflags=flags)


def stop_owned(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=6)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=6)


def available_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def connect_to_local_server(address: str, server: subprocess.Popen) -> Client:
    deadline = time.monotonic() + 18
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError("The owned development server exited during startup. Inspect server.log.")
        try:
            return await asyncio.wait_for(Client.connect(address), 1)
        except (RuntimeError, TimeoutError):
            await asyncio.sleep(0.1)
    raise TimeoutError("The owned development server did not become ready")


async def await_worker(ready: Path, worker: subprocess.Popen) -> None:
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if worker.poll() is not None:
            raise RuntimeError(f"A worker exited during startup. Inspect the log in {ready.parent}.")
        if ready.is_file():
            return
        await asyncio.sleep(0.03)
    raise TimeoutError("A private worker did not become ready")


def start_worker(address: str, queue: str, label: str, target: Path, pause_after_commit: bool) -> tuple:
    work = target.parent
    ready = work / f"{label}.ready"
    command = [
        sys.executable, __file__, "worker", address, queue, str(target), str(ready),
    ]
    if pause_after_commit:
        command.append("--pause-after-commit")
    return start_owned(command, work / f"{label}.log"), ready


def require_result(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def compare(cli: Path, work: Path) -> dict:
    if version("temporalio") != SDK_VERSION:
        raise ValueError(f"Install isolated evaluation dependency temporalio=={SDK_VERSION}")
    cli_build = subprocess.check_output([str(cli), "--version"], text=True, timeout=10).strip()
    if f"version {CLI_VERSION} " not in cli_build:
        raise ValueError(f"Use Temporal CLI {CLI_VERSION} for this evaluation")
    work.mkdir(parents=True, exist_ok=False)
    target = work / "effect-target.sqlite"
    initialize_target(target)
    port = available_port()
    address = f"127.0.0.1:{port}"
    server = start_owned(
        [
            str(cli), "server", "start-dev", "--headless", "--ip", "127.0.0.1",
            "--port", str(port), "--db-filename", str(work / "service-history.sqlite"),
        ],
        work / "server.log",
    )
    children = {"server": server}
    try:
        client = await connect_to_local_server(address, server)
        children["control"], ready = start_worker(address, "control", "control", target, False)
        await await_worker(ready, children["control"])
        samples = []
        for index in range(5):
            flow_id = f"fixture-control-{index}"
            start = time.perf_counter()
            result = await asyncio.wait_for(client.execute_workflow(
                CounterWorkflow.run, flow_id, id=flow_id, task_queue="control",
            ), timeout=12)
            evidence = inspect_target(target, flow_id)
            require_result(result == 1 and evidence == {"attempts": [1], "counter_effects": [1]},
                           "The healthy control did not produce one observed effect")
            samples.append(round((time.perf_counter() - start) * 1000, 2))
        stop_owned(children["control"])
        children["initial"], ready = start_worker(address, "recovery", "initial", target, True)
        await await_worker(ready, children["initial"])
        flow = await client.start_workflow(CounterWorkflow.run, FLOW_ID, id=FLOW_ID, task_queue="recovery")
        pre_crash = await observe_first_commit(target, FLOW_ID, children["initial"])
        interrupted_at = time.perf_counter()
        children["initial"].kill()
        children["initial"].wait(timeout=6)

        children["replacement"], ready = start_worker(address, "recovery", "replacement", target, False)
        await await_worker(ready, children["replacement"])
        result = await asyncio.wait_for(flow.result(), timeout=14)
        recovered_ms = round((time.perf_counter() - interrupted_at) * 1000, 2)
        recovered = inspect_target(target, FLOW_ID)
        history = await asyncio.wait_for(flow.fetch_history(), timeout=6)
        events = [EventType.Name(event.event_type) for event in history.events]
        history_attempts = [
            event.activity_task_started_event_attributes.attempt
            for event in history.events
            if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
        ]
        require_result(result == 1 and recovered == {"attempts": [1, 2], "counter_effects": [1]},
                       "Expected a retried invocation and exactly one independently observed effect")
        require_result(history_attempts == [2] and events[-1] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED",
                       "Expected the persisted workflow result from activity attempt two")
    finally:
        for process in reversed(list(children.values())):
            stop_owned(process)
    require_result(all(process.poll() is not None for process in children.values()),
                   "The comparison did not exit all its owned processes")
    reference = json.loads(EVIDENCE.read_bytes())
    native = [
        case for case in reference["cases"]
        if case["test"] == "test_governed_counter_workflow_recovers_committed_effect_after_process_death"
    ]
    require_result(len(native) == 1 and native[0]["status"] == "passed", "Native comparison evidence is unavailable")
    return {
        "schema_version": 1,
        "cli": cli_build,
        "cli_executable_sha256": sha256(cli.read_bytes()).hexdigest(),
        "python_sdk": SDK_VERSION,
        "server_scope": "Owned loopback CLI development service with SQLite workflow history",
        "healthy_control": {"journeys": 5, "wall_ms": samples, "median_wall_ms": round(statistics.median(samples), 2)},
        "worker_loss": {
            "before_process_kill": pre_crash,
            "after_recovery": recovered,
            "workflow_result": result,
            "recovery_wall_ms": recovered_ms,
            "activity_start_to_close_timeout_ms": 4000,
            "history_activity_attempts": history_attempts,
            "history_events": events,
        },
        "native_reference": {"application_commit": reference["application_commit"], "case": native[0]},
        "owned_process_exit_codes": {label: process.returncode for label, process in children.items()},
        "all_owned_processes_exited": True,
    }


async def observe_first_commit(path: Path, operation_id: str, worker: subprocess.Popen) -> dict:
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if worker.poll() is not None:
            raise RuntimeError("The fault-test worker exited before the orchestrated process kill")
        observed = inspect_target(path, operation_id)
        if observed == {"attempts": [1], "counter_effects": [1]}:
            return observed
        await asyncio.sleep(0.02)
    raise TimeoutError("The independent target did not record the first activity commit")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    run = commands.add_parser("compare")
    run.add_argument("--cli", required=True, type=Path)
    run.add_argument("--work-dir", required=True, type=Path)
    run.add_argument("--output", required=True, type=Path)
    worker = commands.add_parser("worker")
    worker.add_argument("address")
    worker.add_argument("queue")
    worker.add_argument("target", type=Path)
    worker.add_argument("ready", type=Path)
    worker.add_argument("--pause-after-commit", action="store_true")
    args = parser.parse_args()
    if args.mode == "worker":
        asyncio.run(run_worker(args.address, args.queue, args.target, args.ready, args.pause_after_commit))
        return
    result = asyncio.run(compare(args.cli.resolve(strict=True), args.work_dir.resolve()))
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="")


if __name__ == "__main__":
    main()
