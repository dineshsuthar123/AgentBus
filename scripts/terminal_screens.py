"""Render real Textual states from a disposable Linux workspace without private paths."""

import argparse
import asyncio
import subprocess
import tempfile
import time
from pathlib import Path

from agentbus.control.acceptance import _initialize_repository
from agentbus.shell.app import Workspace
from agentbus.shell.session import Session


async def capture(out):
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="syndra-") as temp:
        workspace = _initialize_repository(
            Path(temp) / "calculator", mixed_language=False
        )
        (workspace / "acceptance_tool.py").write_text("def add(a,b): return a+b\n")
        for command in (
            ["add", "acceptance_tool.py"],
            ["commit", "-qm", "Complete tool fixture baseline"],
        ):
            await asyncio.to_thread(
                subprocess.run, ["git", "-C", str(workspace), *command], check=True
            )
        session = Session(workspace)
        try:
            session.connect()
            session.execute("send Create and verify the deterministic calculator.")
            if not session.review:
                raise RuntimeError("Review did not open")
            session.execute("", confirmation=session.review.code)
            deadline = time.monotonic() + 45
            while session.client.run(session.run_id).completed_at is None:
                if time.monotonic() > deadline:
                    raise RuntimeError("run did not settle")
                await asyncio.sleep(0.2)
            if session.client.run(session.run_id).status != "succeeded":
                print(session.execute("report"))
                raise RuntimeError("Calculator fixture failed")
            app = Workspace(session, reduced_motion=True)
            async with app.run_test(size=(142, 37)) as pilot:
                await pilot.pause()
                app.request("timeline")
                while app.busy:
                    await pilot.pause(0.1)
                await pilot.pause()
                app.save_screenshot(filename="timeline.svg", path=str(out))
                await pilot.press("f6")
                app.query_one(
                    "#task"
                ).text = "Review the calculator tests.\nExplain the uncovered boundary cases."
                await pilot.pause()
                app.save_screenshot(filename="composer.svg", path=str(out))
                await pilot.resize_terminal(74, 23)
                await pilot.press("f2", *"help index", "enter")
                await pilot.pause(0.4)
                app.save_screenshot(filename="compact.svg", path=str(out))
                for name in ("timeline.svg", "composer.svg", "compact.svg"):
                    path = out / name
                    svg = path.read_text(encoding="utf-8")
                    path.write_text(
                        "\n".join(line.rstrip() for line in svg.splitlines()) + "\n",
                        encoding="utf-8",
                    )
        finally:
            if session.client:
                session.client.shutdown()
            session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(capture(parser.parse_args().output))
