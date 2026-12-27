"""Real HTTP stalls on an owned loopback fixture, separate from UI-only delays."""

import asyncio
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agentbus.control.models import InfoResponse
from agentbus.shell import _linear_command
from agentbus.shell.app import Workspace
from agentbus.shell.clients import LocalClient
from agentbus.shell.session import Session
from agentbus.shell.transport import Transport


async def until(condition, seconds):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("phase", ["headers", "body"])
@pytest.mark.parametrize("timeout", [False, True])
def test_wire_stall(tmp_path, monkeypatch, phase, timeout):
    stalled = threading.Event()
    release = threading.Event()
    posts = []
    completed = threading.Event()
    finished = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            assert self.headers["Authorization"] == "Bearer fixture"
            if self.path.endswith("/info"):
                self.reply(identity.model_dump(mode="json"))
                return
            assert self.path.endswith("/runs/selected/tasks")
            self.reply({"run_id": "selected", "tasks": []}, slow=True)

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer fixture"
            posts.append(
                (
                    self.path,
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            self.reply(
                {
                    "run_id": "selected",
                    "status": "running",
                    "cancellation_requested": True,
                }
            )

        def reply(self, data, slow=False):
            raw = json.dumps(data).encode()

            def block():
                stalled.set()
                assert release.wait(6)

            try:
                if slow and phase == "headers":
                    block()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if slow and phase == "body":
                    self.wfile.write(raw[:1])
                    self.wfile.flush()
                    block()
                    raw = raw[1:]
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                assert timeout and slow
            finally:
                if slow:
                    finished.set()

    listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=listener.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    identity = InfoResponse(
        agentbus_version="test",
        daemon_id="owned",
        pid=1,
        host="127.0.0.1",
        port=listener.server_port,
        started_at="2026-12-20T00:00:00Z",
        state_database="test",
    )
    session = Session(tmp_path)
    client = LocalClient(
        tmp_path,
        identity,
        Transport("127.0.0.1", listener.server_port, "fixture"),
        None,
        tmp_path,
    )
    client.stale = False
    client._process = object()
    monkeypatch.setattr("agentbus.shell.clients.check_owner", lambda *_: None)

    def run(rid):
        assert rid == "selected"
        return SimpleNamespace(
            run_id=rid,
            version=5,
            status="cancelled" if completed.is_set() else "running",
        )

    monkeypatch.setattr(client, "run", run)
    if timeout:
        request = http.client.HTTPConnection.request

        def shorter(self, method, url, *args, **kwargs):
            if url.endswith("/tasks"):
                self.timeout = 1.5
            return request(self, method, url, *args, **kwargs)

        monkeypatch.setattr(http.client.HTTPConnection, "request", shorter)
    session.client = client
    session.attached = True
    session.run_id = "selected"

    async def exercise():
        app = Workspace(session, reduced_motion=True)
        async with app.run_test(size=(132, 34)):
            app.request("tasks")
            try:
                await until(stalled.is_set, 2)
                app.request("cancel exact reason")
                await until(lambda: session.review and not app.busy, 1)
                assert (
                    "exact reason" in session.review.details
                    and "selected" in session.review.details
                )
                assert not posts
                app.request("", confirmation=session.review.code)
                await until(lambda: not app.busy, 1)
                assert len(posts) == 1 and posts[0][0].endswith("/runs/selected/cancel")
                assert posts[0][1]["reason"] == "exact reason"
                receipt = session.pages
                assert (
                    json.loads(receipt)["cancellation_requested"]
                    and not completed.is_set()
                )
                assert app.reading
                if timeout:
                    await until(lambda: client.stale, 3)
                completed.set()
            finally:
                release.set()
            await until(lambda: not app.reading, 2)
            assert session.pages == receipt and len(posts) == 1
            assert client.stale is timeout
            assert ("STALE" in session.context) is timeout
            assert run("selected").status == "cancelled"
            assert await asyncio.to_thread(client.reconnect) == identity
            assert not client.stale and len(posts) == 1 and session.pages == receipt

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        listener.shutdown()
        listener.server_close()
        thread.join(2)
    assert finished.wait(2) and not thread.is_alive()


def test_plain_interrupt_does_not_cancel_or_launch_followup(monkeypatch, capsys):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def execute(line):
        calls.append(line)
        entered.set()
        assert release.wait(3)

    old = threading.Thread.join

    def interrupt(worker, *args):
        if worker.name == "syndra-plain-read":
            assert entered.wait(1)
            raise KeyboardInterrupt
        return old(worker, *args)

    monkeypatch.setattr(threading.Thread, "join", interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            _linear_command(SimpleNamespace(execute=execute), "tasks")
    finally:
        release.set()
    assert calls == ["tasks"]
    assert "No task cancellation" in capsys.readouterr().out
