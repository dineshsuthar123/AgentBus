from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentbus.cli import COMMANDS
from agentbus.shell.catalogue import BY_NAME
from agentbus.shell.catalogue import COMMANDS as ACTIONS
from agentbus.shell.display import render, visible
from agentbus.shell.launcher import change
from agentbus.shell.session import Session
from agentbus.shell.transport import ShellConnectionError


def test_every_root_has_a_route():
    assert len(BY_NAME) == len(ACTIONS)
    assert all(
        action.operation and action.modes and action.capability for action in ACTIONS
    )
    assert set(COMMANDS) == {
        item.operation for item in ACTIONS if item.name.startswith("cli ")
    } | {"run", "resume", "approve", "reject", "shell", "serve", "studio"}
    assert {"send", "resume", "approve", "reject", "enterprise-cli"} <= BY_NAME.keys()
    assert "cli approve" not in BY_NAME


def test_redirected_input_never_submits_or_imports_tui(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys;from syndra.cli import main; rc=main(['shell','--trust']); "
                "assert 'textual' not in sys.modules and 'agentbus.sandbox.process' not in sys.modules;sys.exit(rc)"
            ),
        ],
        input=b"send dangerous\n",
        capture_output=True,
        cwd=tmp_path,
        timeout=20,
        check=True,
    )
    assert "offline" in json.loads(result.stdout)["state"]
    assert not list(tmp_path.iterdir())


@given(st.text(max_size=250))
def test_no_terminal_instructions(payload):
    output = visible(payload, multiline=False)
    assert all(ord(c) >= 32 and not 127 <= ord(c) <= 159 for c in output)
    assert not set("\u200b\u202e\u2067\ufeff") & set(output)


def test_redaction_and_literal_data():
    assert "private" not in visible('{"bearer_token":"private"}')
    assert "se1." not in visible("se1.example." + "x" * 43)
    assert "cli serve" not in BY_NAME
    value = render(
        {
            "text": "[link=https://evil]x[/link]\x1b]52;c;xx\x07\x90\u202e\nBearer privatedata",
            "reasoning_content": "privatedata",
            "api_key": "privatedata",
        }
    )
    assert "\x1b" not in value and "privatedata" not in value and "\x07" not in value
    assert "<U+202E>" in value and "<U+0090>" in value


def test_fragment_only_owns_its_profile(tmp_path):
    executable = r"C:\Tools With Spaces\python.exe"
    change(tmp_path, "install", executable)
    (path,) = tmp_path.rglob("*.json")
    doc = json.loads(path.read_bytes())["profiles"][0]
    assert doc["commandline"] == f'"{executable}" -I -m syndra.cli shell'
    change(tmp_path, "update", "new.exe")
    assert "new.exe" in path.read_text()
    change(tmp_path, "uninstall", "")
    assert not path.exists()
    path.write_text('{"profiles":[{"guid":"someone-else"}]}')
    with pytest.raises(ValueError):
        change(tmp_path, "uninstall", "")
    assert path.exists()


def test_lost_response_and_double_confirmation(tmp_path):
    session = Session(tmp_path)
    sent = []

    def submit(req):
        sent.append(req)
        raise ShellConnectionError("Lost response")

    session.client = SimpleNamespace(
        stale=False,
        submit=submit,
        resolve=lambda req: (
            {"wrong": False}
            if req is not sent[0]
            else SimpleNamespace(run_id="original")
        ),
    )
    session.attached = True
    session.execute("send one")
    code = session.review.code
    assert "resolve" in session.execute("", confirmation=code)
    assert "Dismissed" in session.execute("", confirmation=code)
    assert "Resolve" in session.execute("send two")
    assert "original" in session.execute("resolve")
    assert len(sent) == 1 and session.run_id == "original"
    assert "one" not in session.execute("history")


def test_keyboard_review_resize_and_paste(tmp_path):
    async def check():
        from textual import events

        from agentbus.shell.app import Workspace

        s = Session(tmp_path)
        app = Workspace(s, reduced_motion=True)
        async with app.run_test(size=(134, 38)) as pilot:
            await pilot.pause()
            assert app.query_one("#rail").display
            for field in ("#palette", "#confirm", "#task"):
                assert not app.query_one(field).cursor_blink
            await pilot.press(*"tru", "f5", "enter")
            await pilot.pause()
            assert s.review and app.focused.id == "confirm"
            app.focused.post_message(events.Paste(s.review.code))
            await pilot.pause()
            assert app.focused.value == ""
            await pilot.press("escape", "f6", "a", "enter")
            app.focused.post_message(events.Paste("中\n[red]\x1b]52;xx\x07"))
            await pilot.pause()
            assert "a\n中" in app.focused.text and "\x1b" not in app.focused.text
            await pilot.resize_terminal(68, 20)
            await pilot.pause()
            assert not app.query_one("#rail").display
            assert not s.review and not s.client
            await pilot.press("f2", *"about", "enter")
            await pilot.pause()
            assert "version" in str(app.query_one("#result").content)
            await pilot.press("ctrl+q")

    asyncio.run(check())


def _retain_shell_failure(session):
    """Synthetic test fixture only. Never include arguments, paths or raw errors."""
    import os
    from pathlib import Path

    from agentbus.execution.state_store import StateStore

    folder = os.environ.get("SYNDRA_TEST_DIAGNOSTICS")
    if not folder:
        return
    data = {
        "schema": 1,
        "utf8": sys.flags.utf8_mode,
        "python": list(sys.version_info[:3]),
        "accepted": bool(session.run_id),
    }
    if session.run_id and session.client:
        store = StateStore(Path(session.client._entry.state_database))
        rid = session.run_id
        data["tasks"] = [
            t.model_dump(
                mode="json",
                include={
                    "position",
                    "attempts",
                    "status",
                    "verifier_status",
                    "reviewer_status",
                    "failure_category",
                },
            )
            for t in store.list_tasks(rid)[:32]
        ]
        data["attempts"] = [
            a.model_dump(
                mode="json",
                include={
                    "attempt_number",
                    "status",
                    "started_at",
                    "completed_at",
                    "error_category",
                },
            )
            for a in store.list_attempts(rid)[:64]
        ]
        data["tools"] = [
            t.model_dump(
                mode="json",
                include={
                    "invocation_sequence",
                    "status",
                    "requested_at",
                    "started_at",
                    "completed_at",
                    "error_category",
                },
            )
            for t in store.list_tool_invocations(rid, limit=64)
        ]
        data["events"] = [
            (row["event_id"], str(row["created_at"]), row["event_type"][:80])
            for row in store.list_events(rid, limit=256)
        ]
    directory = Path(folder)
    directory.mkdir(exist_ok=True, parents=True)
    with (directory / f"calculator-{sys.flags.utf8_mode}.json").open(
        "x", encoding="utf8"
    ) as out:
        json.dump(data, out)


def test_real_daemon_and_installed_cli(tmp_path, monkeypatch):
    from agentbus.control.acceptance import _initialize_repository

    home = tmp_path / "home"
    home.mkdir()
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(home))
    root = _initialize_repository(tmp_path / "workspace 日本語", mixed_language=False)
    (root / "acceptance_tool.py").write_text("def add(a, b): return a + b\n")
    for command in (
        ["add", "acceptance_tool.py"],
        ["commit", "-m", "Complete tool fixture baseline"],
    ):
        subprocess.run(["git", "-C", str(root), *command], check=True)
    s = Session(root)

    def accept(line):
        review = s.execute(line)
        assert s.review, review
        return s.execute("", confirmation=s.review.code)

    try:
        assert "Authenticated" in accept("trust")
        assert "exit 0" in accept("cli version")
        assert "providers" in s.execute("providers")
        assert "status" in s.execute("doctor")
        assert "workspace_id" in accept("index-build")
        assert "workspace_id" in s.execute("index-verify")
        assert "durable" in s.execute(
            'options {"provider":"deterministic","durable":true}'
        )
        assert "Accepted" in accept(
            "send Create and verify the deterministic calculator."
        )
        assert "Detached" in s.execute("detach")
        assert "Offline" in s.execute("cancel stop")
        assert s.run_id in s.execute("reconnect")
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            state = s.client.run(s.run_id)
            if state.completed_at:
                break
            time.sleep(0.3)
        assert state.status == "succeeded", (
            state.status,
            visible(state.failure_reason or ""),
            [
                (
                    task.task_id,
                    task.status,
                    task.attempts,
                    task.verifier_status,
                    task.reviewer_status,
                    task.failure_category,
                    visible(task.failure_message or "")[:1000],
                )
                for task in s.client.tasks(s.run_id).tasks
            ],
        )
        assert s.run_id in s.execute("runs")
        assert s.run_id in s.execute("open " + s.run_id)
        assert s.run_id in s.execute("report")
        assert "generated count" in s.execute("changes")
        assert "Shutdown" in accept("shutdown")
    except BaseException:
        _retain_shell_failure(s)
        raise
    finally:
        s.close()


def test_timeline_groups_presentation_without_discarding_cursor(tmp_path):
    from datetime import UTC, datetime

    session = Session(tmp_path)
    session.run_id = "selected"
    run = SimpleNamespace(
        run_id="selected",
        original_task="Example",
        status="succeeded",
        verifier_status="passed",
        reviewer_status="approved",
        version=2,
        failure_reason=None,
    )
    events = [
        SimpleNamespace(
            sequence=n,
            timestamp=datetime.now(UTC),
            event_type="artifact_recorded",
            task_id="t1",
        )
        for n in range(1, 201, 2)
    ]
    snapshot = SimpleNamespace(
        run=run, events=events, cursor=199, gap=False, approvals=()
    )
    session.client = SimpleNamespace(snapshot=lambda _: snapshot)
    result = session.timeline()
    assert "History gap" not in result
    assert "x80" in result and session.follow and "More events" in result
    assert session.events[-1].sequence == 199
    snapshot.events = []
    snapshot.gap = True
    assert "History gap" in session.timeline() and not session.events
    snapshot.gap = False
    assert "History gap" in session.timeline() and session.gap
    assert not session.follow
