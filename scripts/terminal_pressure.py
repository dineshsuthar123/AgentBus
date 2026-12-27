"""Presentation-only pressure. Run with an installed candidate, psutil and pytest."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import psutil
from textual.events import Key

from agentbus.control.models import EventEnvelope
from agentbus.shell.app import Workspace
from agentbus.shell.session import Session


async def exercise(root):
    client = Session(root)
    client.run_id = "presentation"
    run = SimpleNamespace(
        run_id=client.run_id,
        status="running",
        original_task="Synthetic pressure",
        failure_reason=None,
        verifier_status=None,
        reviewer_status=None,
        version=1,
    )
    snapshot = SimpleNamespace(run=run, events=[], cursor=0, gap=False, approvals=())
    client.client = SimpleNamespace(stale=False, snapshot=lambda _: snapshot)
    client.attached = True
    app = Workspace(client, reduced_motion=True)
    process = psutil.Process()
    async with app.run_test(size=(132, 36)) as pilot:
        await pilot.pause()
        start = time.perf_counter()
        rss = [process.memory_info().rss]
        latencies = []
        page_ms = []
        missed = 0
        stamp = datetime.now(UTC)
        gap_ticks = []
        for tick in range(60):
            await asyncio.sleep(max(0, start + tick - time.perf_counter()))
            if time.perf_counter() > start + tick + 0.1:
                missed += 1
            snapshot.events = [
                EventEnvelope(
                    sequence=n,
                    event_type="tool_activity",
                    run_id=client.run_id,
                    task_id=f"step-{n % 9}",
                    timestamp=stamp,
                )
                for n in range(100 * tick + 1, 100 * tick + 101)
            ]
            snapshot.cursor += 100
            snapshot.gap = tick == 30
            message = client.execute("timeline", poll=True)
            client.follow = False
            # The gap belongs to the selected run. A subsequent clean page
            # cannot prove that the missing history was reconciled.
            visible_gap = "History gap" in message
            if visible_gap:
                gap_ticks.append(tick)
            if (
                [e.sequence for e in client.events]
                != list(range(snapshot.cursor - 79, snapshot.cursor + 1))
                or snapshot.gap != (tick == 30)
                or visible_gap != (tick >= 30)
                or client.gap != (tick >= 30)
            ):
                raise RuntimeError(f"Window or gap mismatch at tick {tick}")
            app.show("Timeline", message)
            before = time.perf_counter()
            app.post_message(Key("q", "q"))
            rendered = asyncio.Event()
            app.call_after_refresh(rendered.set)
            await asyncio.wait_for(rendered.wait(), 2)
            if len(app.query_one("#palette").value) != tick + 1:
                raise RuntimeError("Key missing after refresh")
            latencies.append((time.perf_counter() - before) * 1000)
            client.pages = "x" * 12000
            before = time.perf_counter()
            page = client.page(2)
            page_ms.append((time.perf_counter() - before) * 1000)
            if not page.startswith("Page 2/2"):
                raise RuntimeError("Page mismatch")
            rss.append(process.memory_info().rss)
        await asyncio.sleep(max(0, start + 60 - time.perf_counter()))
        p95 = sorted(latencies)[56]
        growth = (max(rss) - rss[0]) / 2**20
        return {
            "workload": "synthetic 100-event pages at 1 Hz",
            "events": snapshot.cursor,
            "history_gap_ticks": gap_ticks,
            "seconds": time.perf_counter() - start,
            "missed_100ms": missed,
            "peak_growth_mib": growth,
            "max_page_ms": max(page_ms),
            "key_refresh_p95_ms": p95,
            "key_refresh_ms": latencies,
            "result": "PASS"
            if p95 < 100 and growth < 32 and max(page_ms) < 200 and missed == 0
            else "FAIL",
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    with (
        tempfile.TemporaryDirectory() as directory,
        options.output.open("x", encoding="utf-8") as file,
    ):
        try:
            report = asyncio.run(exercise(Path(directory)))
        except Exception as exc:
            json.dump({"result": "FAIL", "error": type(exc).__name__}, file)
            raise
        json.dump(report, file, indent=2)
        raise SystemExit(int(report["result"] != "PASS"))
