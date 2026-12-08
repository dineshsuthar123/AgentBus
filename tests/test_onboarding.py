from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
import requests

pytest.importorskip("fastapi")
uvicorn = pytest.importorskip("uvicorn")

from agentbus.onboarding.common import Contact, PrivateDatabase, RETENTION, digest
from agentbus.onboarding.local import LocalOnboarding, _SCHEMA as LOCAL_SCHEMA
from agentbus.onboarding.service import Receiver, _RETRY_WINDOW, create_receiver

SENDER = "syndra@example.test"
FOUNDER = "founder@example.test"
USER = "avery@example.test"
GUIDE = "https://docs.example.test/AgentBus/docs/first-run/"
HELP = "https://docs.example.test/AgentBus/docs/troubleshooting/"


class MailCatcher:
    def __init__(self):
        self.attempts = []
        self.messages = {}
        self.fail_user_once = False
        self.lose_user_response_once = False
        self.lock = threading.Lock()

    def deliver(self, key, message):
        with self.lock:
            self.attempts.append(key)
            if key.endswith("/user") and self.fail_user_once:
                self.fail_user_once = False
                return 503, {}
            previous = self.messages.setdefault(key, message)
            if previous != message:
                return 409, {"name": "invalid_idempotent_request"}
            if key.endswith("/user") and self.lose_user_response_once:
                self.lose_user_response_once = False
                return None, None
            return 200, {"id": key}

    def write_examples(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        for key, message in self.messages.items():
            kind = key.rsplit("/", 1)[1]
            (directory / f"{kind}.html").write_text(
                f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{message["subject"]}</title>'
                f'<body><main>{message["html"]}</main></body></html>', encoding="utf-8",
            )
            (directory / f"{kind}.txt").write_text(message["text"], encoding="utf-8")


@pytest.fixture
def mail_catcher():
    catcher = MailCatcher()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.path != "/emails" or self.headers.get("Authorization") != "Bearer sandbox-key":
                self.send_error(401)
                return
            request = self.rfile.read(int(self.headers["Content-Length"]))
            status, response = catcher.deliver(self.headers["Idempotency-Key"], json.loads(request))
            if status is not None:
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield catcher, f"http://127.0.0.1:{server.server_port}/emails"
        finally:
            server.shutdown()
            thread.join(timeout=5)


@contextmanager
def serve(app=None, listener=None):
    with socket.socket() if listener is None else listener as listener:
        if app is None:
            listener.bind(("127.0.0.1", 0))
            yield listener
            return
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(300):
                if server.started:
                    break
                time.sleep(.02)
            assert server.started
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


@pytest.fixture
def receiver(tmp_path, mail_catcher):
    catcher, url = mail_catcher
    directory = tmp_path / "service"
    return Receiver(directory, sender=SENDER, founder=FOUNDER, guide=GUIDE, help_url=HELP,
                    api_key="sandbox-key", provider_url=url), directory, catcher


def test_offline_queue_reconnect_partial_failure_and_ambiguous_acceptance(receiver, tmp_path):
    server, directory, catcher = receiver
    token = Receiver.issue(directory)
    catcher.fail_user_once = True
    catcher.lose_user_response_once = True
    with serve() as listener:
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        local_dir = tmp_path / "local"
        local = LocalOnboarding(local_dir, origin, token)
        contact = Contact(name="Avery <Demo>", email=USER)
        assert local.visit(contact=contact) == "unavailable"
        assert local.visit() == "offer"
        assert local.visit(contact=contact) == "queued"
        assert local.visit(contact=Contact(name="Second submission", email=USER)) == "queued"
        assert local.visit(retry=True) == "queued"
        assert catcher.messages == {}
        local_db = PrivateDatabase(local_dir, LOCAL_SCHEMA)
        with local_db.transaction() as db:
            db.execute("UPDATE first_launch SET next_retry = 0")
            event = db.execute("SELECT event_id FROM first_launch").fetchone()[0]
        with serve(create_receiver(server, worker=False), listener):
            local = LocalOnboarding(local_dir, origin, token)  # fresh process configuration
            assert local.visit(retry=True) == "accepted"
            with local_db.transaction() as db:
                assert tuple(db.execute("SELECT name, email FROM first_launch").fetchone()) == (None, None)
            assert server.deliver_one()
            assert server.deliver_one()
            assert server.status(digest(token), event)["deliveries"] == {"founder": "sent", "user": "queued"}
            for expected_messages in (2, 2):
                with server.db.transaction() as db:
                    db.execute("UPDATE delivery SET next_attempt = 0 WHERE state = 'queued'")
                assert server.deliver_one()
                assert len(catcher.messages) == expected_messages
            assert not server.deliver_one()
            assert [key.rsplit("/", 1)[1] for key in catcher.attempts] == ["founder", "user", "user", "user"]
            with local_db.transaction() as db:
                db.execute("UPDATE first_launch SET next_retry = 0")
            assert local.visit(retry=True) == "sent"
            assert local.visit(contact=contact) == "sent"
            assert all(message["from"] == SENDER for message in catcher.messages.values())
            founder, user = catcher.messages.values()
            assert founder["to"] == [FOUNDER] and user["to"] == [USER]
            assert "Avery &lt;Demo&gt;" in founder["html"] and "Avery <Demo>" in founder["text"]
            assert GUIDE in user["html"] and HELP in user["text"]
            with server.db.transaction() as db:
                assert db.execute("SELECT count(*) FROM delivery WHERE payload IS NOT NULL").fetchone()[0] == 0


def test_receiver_auth_validation_concurrency_and_expiry(receiver, tmp_path):
    server, directory, catcher = receiver
    token = Receiver.issue(directory)
    headers = {"Authorization": f"Bearer {token}"}
    event = {"event_id": uuid4().hex, "name": "Avery Demo", "email": USER, "version": "0.6.0b1", "platform": "win32",
             "observed_at": datetime.now(UTC).isoformat(), "consent": "first-launch-v1"}
    with serve() as listener, serve(create_receiver(server, worker=False), listener) as origin:
        url = f"{origin}/v1/register"
        assert requests.post(url, json=event, timeout=4).status_code == 401
        assert requests.post(url, json=event, headers={**headers, "Origin": "https://preview.example.test"}, timeout=4).status_code == 401
        invalid = requests.post(url, json={**event, "founder": "attacker@example.test"}, headers=headers, timeout=4)
        assert invalid.status_code == 422 and USER not in invalid.text
        assert requests.post(url, json={**event, "name": "x" * 5000}, headers=headers, timeout=4).status_code == 413
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(lambda _: requests.post(url, json=event, headers=headers, timeout=8).status_code, range(12)))
        assert statuses == [202] * 12
        assert requests.post(url, json={**event, "event_id": uuid4().hex}, headers=headers, timeout=4).status_code == 409
        with server.db.transaction() as db:
            assert db.execute("SELECT count(*) FROM delivery").fetchone()[0] == 2
            db.execute("UPDATE delivery SET first_attempt = ?", (int(time.time()) - _RETRY_WINDOW - 1,))
        assert not server.deliver_one()
        assert server.status(digest(token), event["event_id"])["state"] == "unconfirmed"
        assert catcher.messages == {}
        assert requests.post(f"{origin}/v1/status", json={"event_id": event["event_id"]},
                             headers={"Authorization": f"Bearer {Receiver.issue(directory)}"}, timeout=4).status_code == 410
        with server.db.transaction() as db:
            db.execute("UPDATE events SET expires = 0")
        assert not server.deliver_one()
        with server.db.transaction() as db:
            assert db.execute("SELECT count(*) FROM delivery").fetchone()[0] == 0

    queue = LocalOnboarding(tmp_path / "expires", "http://127.0.0.1:1", token)
    assert queue.visit() == "offer"
    assert queue.visit(contact=Contact(name="Avery Demo", email=USER)) == "queued"
    with PrivateDatabase(queue.directory, LOCAL_SCHEMA).transaction() as db:
        db.execute("UPDATE first_launch SET observed_at = observed_at - ?", (RETENTION + 1,))
    assert queue.visit() == "expired"
    assert USER.encode() not in (queue.directory / "onboarding.sqlite3").read_bytes()


@pytest.mark.skipif(not os.environ.get("SYNDRA_ONBOARDING_WHEEL_PYTHON"), reason="Requires a freshly installed wheel and Playwright")
def test_installed_wheel_studio_in_real_browser(receiver, tmp_path):
    server, directory, catcher = receiver
    root = Path(__file__).resolve().parents[1]
    evidence = Path(os.environ["SYNDRA_ONBOARDING_EVIDENCE"]).resolve()
    with serve() as listener, serve(create_receiver(server), listener) as origin:
        env = dict(os.environ, SYNDRA_ONBOARDING_SANDBOX_URL=origin, SYNDRA_ONBOARDING_TEST_DIR=str(tmp_path),
                   SYNDRA_ONBOARDING_EVIDENCE=str(evidence), SYNDRA_ONBOARDING_SANDBOX_TOKEN=Receiver.issue(directory))
        subprocess.run(["node", "scripts/onboarding-smoke.mjs"], cwd=root / "studio", env=env, timeout=240, check=True)
    assert len(catcher.messages) == 2
    assert len(catcher.attempts) == 2
    assert {message["to"][0] for message in catcher.messages.values()} == {FOUNDER, USER}
    catcher.write_examples(evidence)
