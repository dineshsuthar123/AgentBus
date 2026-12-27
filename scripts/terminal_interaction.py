"""Bounded real terminal interaction against an installed, disposable local daemon."""

import argparse
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

clock = time.perf_counter_ns


def child(path):
    from agentbus.shell import main
    from agentbus.shell.clients import LocalClient

    original = LocalClient.snapshot
    cancel = LocalClient.cancel

    with path.open("x", encoding="ascii", buffering=1) as log:

        def observe(self, rid):
            result = original(self, rid)
            events = [
                [e.sequence, e.payload["ordinal"]]
                for e in result.events
                if e.event_type == "probe"
            ]
            print(
                json.dumps({"time": clock(), "events": events, "gap": result.gap}),
                file=log,
            )
            return result

        def send(self, rid, reason):
            print(
                json.dumps({"time": clock(), "cancel": reason == "interaction drill"}),
                file=log,
            )
            return cancel(self, rid, reason)

        LocalClient.snapshot = observe
        LocalClient.cancel = send
        return main(["--no-animation"])


def trial(root, report):
    import runpy

    Terminal = runpy.run_path(str(Path(__file__).with_name("terminal_probe.py")))[
        "Terminal"
    ]
    from agentbus.control.acceptance import (
        _initialize_repository,
        _wait_for_provider_operation,
    )
    from agentbus.execution.state_store import StateStore
    from agentbus.shell.session import Session

    os.environ.update(HOME=str(root.parent), USERPROFILE=str(root.parent))
    session = Session(_initialize_repository(root, mixed_language=False))
    log = root.parent / "pages.jsonl"
    terminal = None
    producer = None
    count = 600
    try:
        session.connect()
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
        rid = session.run_id
        db = Path(session.client._entry.state_database)
        try:
            _wait_for_provider_operation(db, rid)
        except TimeoutError:
            report["setup_status"] = session.client.run(rid).status
            raise
        store = StateStore(db)
        terminal = Terminal(
            str(root),
            False,
            report,
            home=str(root.parent),
            command=[
                sys.executable,
                "-I",
                "-X",
                "utf8=0",
                str(Path(__file__).resolve()),
                "--child",
                str(log),
            ],
        )

        def review(send):
            pattern = r"Type ([a-f0-9]{6}) to confirm"
            rows = terminal.expect(
                lambda rows: re.search(pattern, rows[-3]), "review", send
            )
            return re.search(pattern, rows[-3])[1] + "\r"

        terminal.expect(lambda rows: "Command   /" in rows[-3], "entry")
        terminal.expect(
            lambda rows: "CONNECTED" in "".join(rows[:3]),
            "attached",
            review("attach\r"),
        )
        terminal.expect(
            lambda rows: rid in "".join(rows), "selected run", "open " + rid + "\r"
        )
        start = clock()
        produced = report["producer"] = []

        def produce():
            for base in range(0, count, 10):
                time.sleep(max(0, base / 100 - (clock() - start) / 1e9))
                with store._write_transaction() as conn:
                    batch = [
                        [
                            store._insert_event(
                                conn, rid, None, "probe", {"ordinal": i}
                            ),
                            i,
                        ]
                        for i in range(base, base + 10)
                    ]
                timestamp = (clock() - start) / 1e9
                produced.extend([*item, timestamp] for item in batch)

        producer = threading.Thread(target=produce)
        producer.start()
        terminal.expect(lambda rows: "probe" in "".join(rows), "probe ingestion")
        command = "cancel interaction drill"
        report["echo_ms"] = []
        for i, char in enumerate(command, 1):
            if i == 6:
                terminal.write("\x1b[6~")
                with terminal.condition:
                    terminal.screen.resize(lines=26, columns=80)
                    terminal.resize()
                time.sleep(0.25)
            then = clock()
            if char == " ":
                continue
            token = command[i - 2 : i] if i > 1 and command[i - 2] == " " else char
            terminal.field(command[:i], token)
            report["echo_ms"].append((clock() - then) / 1e6)
            time.sleep(0.08)
        report["typed_during_ingest"] = producer.is_alive()
        # The production cutoff is fixed even when the review pauses following.
        producer.join(10)
        until = clock() + 8_000_000_000
        while clock() < until:
            lines = log.read_bytes().split(b"\n")[:-1]
            pages = [json.loads(line) for line in lines]
            seen = [
                [*event, (page["time"] - start) / 1e9]
                for page in pages
                for event in page["events"]
            ]
            if len(seen) >= count:
                break
            time.sleep(0.05)
        ordered = len(produced) == count and [e[:2] for e in produced] == [
            e[:2] for e in seen
        ]
        report.update(
            ordered=ordered,
            consumer=seen,
            gaps=sum(bool(p["gap"]) for p in pages),
            backlog_at_end=count - sum(t <= count / 100 for _, _, t in seen),
            max_age_s=max((s[2] - p[2] for p, s in zip(produced, seen)), default=None),
            drain_s=max(0, seen[-1][2] - count / 100) if ordered else None,
        )
        then = clock()
        code = review("\r")
        report["review_ms"] = (clock() - then) / 1e6
        terminal.expect(
            lambda rows: (
                "cancellation_requested" in "".join(rows)
                and "true" in "".join(rows).lower()
            ),
            "cancellation acknowledgement",
            code,
        )
        report["ack_ms"] = (clock() - then) / 1e6
        until = clock() + 10_000_000_000
        while clock() < until and not session.client.run(rid).completed_at:
            time.sleep(0.05)
        report.update(
            status=session.client.run(rid).status,
            observed_terminal_ms=(clock() - then) / 1e6,
        )
        sends = [
            json.loads(line)["cancel"]
            for line in log.read_bytes().splitlines()
            if b'"cancel"' in line
        ]
        report["sends"] = len(sends)
        if not (
            ordered
            and not report["gaps"]
            and sends == [True]
            and report["status"] == "cancelled"
            and report["typed_during_ingest"]
        ):
            raise ValueError("Interaction contract failed")
    finally:
        try:
            if producer:
                producer.join(10)
            if terminal and not terminal.closed:
                terminal.write("\x11")
                terminal.finish()
        finally:
            if session.client:
                if (
                    session.run_id
                    and not session.client.run(session.run_id).completed_at
                ):
                    session.client.cancel(session.run_id, "fixture cleanup")
                session.client.shutdown()
            session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--child", type=Path)
    group.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.child:
        raise SystemExit(child(args.child))
    report = {"platform": sys.platform, "result": "FAIL", "count": 600, "cutoff_s": 6}
    with args.output.open("x", encoding="ascii") as out:
        try:
            with tempfile.TemporaryDirectory() as home:
                trial(Path(home) / "repo", report)
            report["result"] = "PASS"
        finally:
            json.dump(report, out)
