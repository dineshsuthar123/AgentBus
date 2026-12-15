"""Run in source and against the installed artifact on both operating systems."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentbus.config import AgentBusConfig
from agentbus.control.acceptance import _initialize_repository
from agentbus.control.registry import DaemonRegistry
from agentbus.shell.clients import LocalClient
from agentbus.shell.continuity import Handoff
from agentbus.shell.session import Session
from agentbus.shell.transport import ShellConnectionError


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    return _initialize_repository(
        tmp_path / "handoff space \u65e5", mixed_language=False
    )


def test_lease_bound_to_live_process_and_revocable(workspace):
    cfg = AgentBusConfig(
        workspace_dir=str(workspace), state_dir=str(workspace.parent / "state")
    )
    owner = LocalClient.start(cfg, share=True)
    try:
        entry = owner._entry
        token = owner._transport._token.get_secret_value()
        assert token not in Path(entry.registry_path).read_text(encoding="utf8")
        lease = owner.handoff
        for changed in (
            {"process_start_identity": "reused"},
            {"port": 1},
            {"protocol_version": "old"},
            {"daemon_id": "other"},
            {"pid": entry.pid + 1},
            {"state_database": "other"},
        ):
            with pytest.raises(ShellConnectionError):
                lease.credential(entry.model_copy(update=changed))
        wrong = Handoff(workspace.parent, cfg.state_database_path)
        with pytest.raises(ShellConnectionError):
            wrong.credential(entry)
        peer = LocalClient.attach(cfg)
        try:
            assert peer.info().daemon_id == entry.daemon_id
            with pytest.raises(ShellConnectionError):
                peer.shutdown()
            owner.revoke_handoff()
            with pytest.raises(ShellConnectionError):
                peer.runs()
            with pytest.raises(ShellConnectionError):
                LocalClient.attach(cfg)
            assert owner.runs().runs == []
        finally:
            peer.close()
    finally:
        owner.shutdown()


def test_durable_intent_conflict_corruption_and_permissions(workspace):
    lease = Handoff(workspace, workspace / "db")
    s = Session(workspace)
    request = s.request("fixture marker private only")
    lease.reserve(request)
    with pytest.raises(ShellConnectionError):
        lease.reserve(s.request("second"))
    lease.finish(s.request("different"))
    assert lease.pending() == request
    path = lease.directory / "pending"
    if os.name == "nt":
        assert b"fixture marker" not in path.read_bytes()
    else:
        assert path.stat().st_mode & 0o077 == 0
        path.chmod(0o644)
        with pytest.raises(ShellConnectionError):
            lease.pending()
        path.chmod(0o600)
    path.write_bytes(b"corrupt")
    with pytest.raises(ShellConnectionError):
        lease.pending()


def test_owner_dies_before_receiving_run_and_fresh_terminal_reconciles(workspace):
    # Kill the initiating shell after the backend commits but before select().
    # Use a private startup pipe only for the accepted run ID, never the key.
    script = """
import sys,time
sys.path.insert(0,sys.argv[1])
from pathlib import Path
from agentbus.shell.session import Session
from agentbus.control.acceptance import _wait_for_provider_operation
s=Session(Path(sys.argv[2]))
s.connect()
submit=s.client.submit
def lose(req):
    accepted=submit(req)
    _wait_for_provider_operation(Path(s.client._entry.state_database),accepted.run_id)
    print(accepted.run_id,flush=True)
    time.sleep(60)
s.client.submit=lose
s.submit(s.request("Continuity fixture",{"deterministic":{"profile":"cancellation-two-task","latency_seconds":40,"latency_roles":["coder"]}}))
"""
    import queue
    import threading

    import agentbus

    owner = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-X",
            f"utf8={sys.flags.utf8_mode}",
            "-c",
            script,
            str(Path(agentbus.__file__).resolve().parents[1]),
            str(workspace),
        ],
        cwd=workspace,
        stdout=subprocess.PIPE,
    )
    received = queue.Queue()
    threading.Thread(
        target=lambda: received.put(owner.stdout.readline()), daemon=True
    ).start()
    try:
        rid = received.get(timeout=45).decode("ascii").strip()
        assert rid
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.wait(timeout=5)
        owner.stdout.close()
    fresh = Session(workspace)
    try:
        assert "REVIEW" in fresh.execute("attach")
        assert fresh.client is None
        assert "Uncertain" in fresh.execute("", confirmation=fresh.review.code)
        request = fresh.uncertain
        assert request and request.task == "Continuity fixture"
        assert "Resolve" in fresh.execute("send duplicate")
        assert rid in fresh.execute("resolve")
        assert fresh.uncertain is None
        assert [r.run_id for r in fresh.client.runs().runs] == [rid]
        fresh.client.cancel(rid, "fixture cleanup")
    finally:
        fresh.close()
    deadline = time.monotonic() + 15
    while DaemonRegistry().list() or list(fresh.handoff.directory.glob("*.lease")):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    # Another response can be lost right before a daemon restart. Only a
    # freshly authenticated lookup of the original full intent may clear it.
    fresh.handoff.reserve(request)
    restarted = Session(workspace)
    try:
        assert "Uncertain" in restarted.connect()
        assert restarted.client._entry.daemon_id != fresh.client._entry.daemon_id
        assert rid in restarted.execute("resolve")
        assert len(restarted.client.runs().runs) == 1
        assert not restarted.handoff.pending()
        assert request.submission_key not in json.dumps(list(restarted.history))
    finally:
        if restarted.client:
            restarted.client.shutdown()
        restarted.close()


def test_incomplete_finite_page_never_authorizes_cursor_advance(tmp_path):
    from contextlib import contextmanager

    from agentbus.shell.events import Cursor

    class LostPage:
        def __init__(self):
            self.headers = {"X-Syndra-Page": "1"}

        @contextmanager
        def response(self, *args, **kwargs):
            yield self

        def readline(self, limit):
            raise TimeoutError

    cursor = Cursor(tmp_path, "db", "run")
    with pytest.raises(ShellConnectionError, match="Incomplete page"):
        cursor.page(LostPage(), "/events", "run")
    assert not cursor.path.exists()


def test_cancel_review_preempts_read_and_late_result_does_not_replace_it(tmp_path):
    import asyncio
    import threading
    from types import SimpleNamespace

    from agentbus.shell.app import Workspace

    async def exercise():
        release = threading.Event()
        stalled = threading.Event()
        calls = []
        run = SimpleNamespace(version=1)

        def tasks(rid):
            stalled.set()
            assert release.wait(5)
            return "late dashboard"

        s = Session(tmp_path)
        s.attached = True
        s.run_id = "run"
        s.client = SimpleNamespace(
            stale=False,
            tasks=tasks,
            run=lambda rid: run,
            cancel=lambda rid, why: calls.append((rid, why)) or "requested",
        )
        app = Workspace(s, reduced_motion=True)
        async with app.run_test(size=(132, 34)) as pilot:
            app.request("tasks")
            try:
                assert await asyncio.to_thread(stalled.wait, 2)
                app.request("cancel operator")
                for _ in range(100):
                    if s.review and not app.busy:
                        break
                    await asyncio.sleep(0.01)
                assert s.review and not calls
                code = s.review.code
            finally:
                release.set()
            await app.workers.wait_for_complete()
            assert s.review.code == code and app.focused.id == "confirm"
            await pilot.press(*code, "enter")
            await app.workers.wait_for_complete()
            assert calls == [("run", "operator")] and s.pages == "requested"

    asyncio.run(exercise())
