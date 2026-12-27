"""Real authenticated loopback traffic and stalled-response cancellation drill."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import tempfile
import threading
import time
from pathlib import Path

from textual.widgets import Input

from agentbus.control.acceptance import (
    _initialize_repository,
    _wait_for_provider_operation,
)
from agentbus.execution.state_store import StateStore
from agentbus.shell.app import Workspace
from agentbus.shell.session import Session

clock = time.monotonic


async def until(condition, seconds):
    end = clock() + seconds
    while not condition():
        if clock() >= end:
            raise TimeoutError("milestone missing")
        await asyncio.sleep(0.01)


async def cancel(session, app, report):
    client = session.client
    rid = session.run_id
    await asyncio.to_thread(
        _wait_for_provider_operation, Path(client._entry.state_database), rid
    )
    original = client.tasks
    release = threading.Event()
    stalled = threading.Event()

    def delay(run_id):
        response = original(run_id)
        stalled.set()
        release.wait(8)
        return response

    client.tasks = delay
    app.request("tasks")
    await until(stalled.is_set, 4)
    try:
        start = clock()
        field = app.query_one("#palette", Input)
        field.value = "cancel supervised drill"
        app.on_input_submitted(Input.Submitted(field, field.value))
        await until(lambda: session.review and app.focused.id == "confirm", 2)
        report["review_ms"] = (clock() - start) * 1000
        confirm = app.query_one("#confirm", Input)
        app.on_input_submitted(Input.Submitted(confirm, session.review.code))
        await until(lambda: not app.busy and session.review is None, 2)
        report["response_ms"] = (clock() - start) * 1000
        report["acknowledged_during_stall"] = bool(
            json.loads(session.pages)["cancellation_requested"]
        )
    except TimeoutError:
        report["acknowledged_during_stall"] = False
    finally:
        release.set()
        client.tasks = original
        if not report.get("acknowledged_during_stall"):
            client.cancel(rid, "fixture cleanup")
    await until(lambda: client.run(rid).completed_at is not None, 10)
    report["terminal_ms"] = (clock() - start) * 1000
    report["status"] = client.run(rid).status
    changes = client.changes(rid)
    report["change_records"] = len(changes.changes)
    report["source_effects"] = [
        f.path for f in changes.changes if f.tracked or not f.generated
    ]
    report["changes_truncated"] = changes.truncated


async def burst(session, app, report, count):
    import psutil

    client = session.client
    store = StateStore(Path(client._entry.state_database))
    produced, seen, pages, rss, keys = [], [], [], [], []
    snapshot = client.snapshot
    process = psutil.Process()
    start = clock()

    def observe(rid):
        then = clock()
        result = snapshot(rid)
        now = clock()
        for event in result.events:
            if event.event_type == "probe":
                seen.append((event.sequence, event.payload["ordinal"], now - start))
        pages.append(
            (now - start, now - then, result.cursor, result.gap, result.run.status)
        )
        return result

    def produce():
        # Ten events per durable transaction at 10 Hz. Report actual commit
        # times so a slow producer cannot masquerade as successful ingestion.
        for base in range(0, count, 10):
            time.sleep(max(0, start + base / 100 - clock()))
            with store._write_transaction() as conn:
                batch = [
                    (
                        store._insert_event(
                            conn, session.run_id, None, "probe", {"ordinal": i}
                        ),
                        i,
                    )
                    for i in range(base, min(base + 10, count))
                ]
            committed = clock() - start
            produced.extend((seq, i, committed) for seq, i in batch)

    client.snapshot = observe
    session.follow = True
    producer = asyncio.create_task(asyncio.to_thread(produce))
    field = app.query_one("#palette", Input)
    while clock() < start + count / 100 + 30 and len(seen) < count:
        if (
            pages
            and not session.follow
            and not getattr(app, "reading", False)
            and not app.busy
        ):
            report["follow_ended"] = True
            break
        rss.append(process.memory_info().rss)
        then = clock()
        field.value = f"probe{len(keys)}"
        signal = asyncio.Event()
        app.call_after_refresh(signal.set)
        await asyncio.wait_for(signal.wait(), 2)
        keys.append((clock() - then) * 1000)
        await asyncio.sleep(0.25)
    await producer
    client.snapshot = snapshot
    delays = [b[2] - a[2] for a, b in zip(produced, seen)]
    ordered = [a[:2] for a in seen] == [a[:2] for a in produced]
    report.update(
        producer=produced,
        consumer=seen,
        pages=pages,
        ordered=ordered,
        producer_overrun_s=max(0, produced[-1][2] - count / 100),
        max_commit_delay_s=max(t - (i // 10) / 10 for _, i, t in produced),
        backlog_at_end=count - sum(t <= count / 100 for _, _, t in seen),
        max_age_s=max(delays, default=None),
        drain_s=max(0, seen[-1][2] - count / 100) if ordered else None,
        memory_growth=max(rss) - rss[0],
        refresh_ms=keys,
        retained=len(session.events),
    )


async def run(home, report, count):
    os.environ.update(HOME=str(home), USERPROFILE=str(home))
    for scenario in ("cancel", "traffic"):
        await exercise(home / scenario, report, count)


async def exercise(root, report, count):
    session = Session(_initialize_repository(root, mixed_language=False))
    try:
        session.connect()

        def submit():
            session.submit(
                session.request(
                    "Exercise cooperative cancellation.",
                    {
                        "deterministic": {
                            "profile": "cancellation-two-task",
                            "latency_seconds": 60,
                            "latency_roles": ["coder"],
                        }
                    },
                )
            )
            session.follow = False

        submit()
        app = Workspace(session, reduced_motion=True)
        async with app.run_test(size=(132, 34)):
            if root.name == "cancel":
                await cancel(session, app, report)
                return
            # Exercise the actual poll cadence with a long-lived selected run.
            try:
                await asyncio.to_thread(
                    _wait_for_provider_operation,
                    Path(session.client._entry.state_database),
                    session.run_id,
                )
                await burst(session, app, report, count)
            finally:
                if not session.client.run(session.run_id).completed_at:
                    session.client.cancel(session.run_id, "fixture cleanup")
    finally:
        if session.client:
            session.client.shutdown()
        session.close()


def verdicts(report):
    """Apply each registered limit to the original measurement boundary."""
    pages = report["pages"]
    durations = [page[1] * 1000 for page in pages]
    refresh = sorted(report["refresh_ms"])
    report["slow_pages"] = [
        {"index": i, "elapsed_ms": d} for i, d in enumerate(durations) if d >= 200
    ]
    p95 = refresh[math.ceil(0.95 * len(refresh)) - 1] if refresh else None
    report["refresh_p95_ms"] = p95
    return {
        "ordered_delivery": report["ordered"]
        and len(report["consumer"]) == report["count"]
        and [r[1] for r in report["consumer"]] == list(range(report["count"])),
        "ack_during_stall": report["acknowledged_during_stall"],
        "terminated": report["status"] == "cancelled",
        "effects_reconciled": not report["changes_truncated"],
        "whole_page_under_200ms": bool(pages) and max(durations) < 200,
        "refresh_p95_under_100ms": p95 is not None and p95 < 100,
        "no_gap": not any(page[3] for page in pages),
        "bounded_window": report["retained"] <= 80,
        "memory_under_32MiB": report["memory_growth"] < 32 * 1024**2,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--count", type=int, default=6000)
    args = p.parse_args()
    report = {
        "schema": 2,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "count": args.count,
    }
    with args.output.open("x", encoding="utf8") as out:
        try:
            with tempfile.TemporaryDirectory() as directory:
                asyncio.run(run(Path(directory), report, args.count))
                report["verdicts"] = verdicts(report)
        finally:
            json.dump(report, out)
    return int(not all(report["verdicts"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
