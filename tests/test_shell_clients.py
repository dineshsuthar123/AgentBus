from __future__ import annotations

import io
import json
import secrets
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbus.config import AgentBusConfig
from agentbus.control.acceptance import _initialize_repository
from agentbus.control.event_stream import encode_sse
from agentbus.control.lifecycle import IdleShutdownMonitor
from agentbus.control.models import (
    DeterministicProviderOptions,
    EventEnvelope,
    RunCreateRequest,
)
from agentbus.shell.clients import LocalClient
from agentbus.shell.enterprise import EnterpriseClient, EnterpriseProfile
from agentbus.shell.events import Cursor
from agentbus.shell.transport import ShellConnectionError, Transport


def test_real_parent_handshake_submission_replay_and_approval(tmp_path: Path) -> None:
    workspace = _initialize_repository(
        tmp_path / "workspace with spaces", mixed_language=False
    )
    config = AgentBusConfig(
        workspace_dir=str(workspace), state_dir=str(tmp_path / "state")
    )
    registry = tmp_path / "registry.json"
    cursors = tmp_path / "cursors"
    client = LocalClient.start(config, registry_path=registry, cursor_dir=cursors)
    try:
        token = client._transport._token.get_secret_value()
        assert token and token not in repr(client)
        assert token not in repr(client._process.args)
        assert token not in registry.read_text(encoding="utf-8")
        assert token.encode() not in config.state_database_path.read_bytes()
        with pytest.raises(ShellConnectionError, match="active daemon"):
            LocalClient.start(config, registry_path=registry)
        with pytest.raises(ShellConnectionError, match="Workspace mismatch"):
            client.validate_workspace(str(tmp_path))
        assert client.validate_workspace(str(workspace)).is_git_repository
        assert client.runs().runs == []
        index = client.index_build(str(workspace), trusted=True)
        assert client.index_attach(str(workspace)).workspace_id == index.workspace_id
        assert (
            client.index_verify(index.workspace_id).workspace_id == index.workspace_id
        )

        request = RunCreateRequest(
            task="Delete the deterministic target only after exact approval.",
            workspace=str(workspace),
            durable=True,
            provider="deterministic",
            submission_key=uuid4().hex,
            deterministic=DeterministicProviderOptions(profile="tool-delete-approval"),
        )
        accepted = client.submit(request)
        client.detach()
        with pytest.raises(ShellConnectionError, match="stale"):
            client.cancel(accepted.run_id)
        assert client.reconnect().daemon_id == client._entry.daemon_id
        assert client.resolve(request).run_id == accepted.run_id
        deadline = time.monotonic() + 40
        while True:
            approvals = client.approvals(accepted.run_id).approvals
            if approvals:
                break
            assert time.monotonic() < deadline, client.run(accepted.run_id).status
            time.sleep(0.1)

        approval = approvals[0]
        assert approval.state == "pending"
        assert approval.affected_paths == ["delete_me.txt"]
        snapshot = client.snapshot(accepted.run_id)
        assert snapshot.events and not snapshot.gap
        assert snapshot.cursor == snapshot.events[-1].sequence
        assert snapshot.approvals == (approval,)
        client.detach()
        client.reconnect()
        following = client.snapshot(accepted.run_id)
        assert not following.gap
        assert all(event.sequence > snapshot.cursor for event in following.events)
        assert token not in next(cursors.iterdir()).read_text(encoding="utf-8")
        assert len(client.runs().runs) == 1
        stale = approval.model_copy(update={"revision": approval.revision + 1})
        with pytest.raises(ShellConnectionError, match="changed"):
            client.decide(stale, approve=True, reason="should not dispatch")
        denied = client.decide(approval, approve=False, reason="retain the fixture")
        assert denied.approval.state == "rejected"
        with pytest.raises(ShellConnectionError, match="changed"):
            client.decide(
                approval, approve=True, reason="another client already rejected"
            )
        assert (workspace / "delete_me.txt").exists()
    finally:
        client.shutdown()
    assert not json.loads(registry.read_text(encoding="utf-8"))["daemons"]


def test_detach_never_interrupts_active_work() -> None:
    detached = threading.Event()
    active = True
    monitor = IdleShutdownMonitor(
        SimpleNamespace(),
        SimpleNamespace(),
        timeout_seconds=0,
        parent_detached=detached,
        has_active_work=lambda: active,
    )
    detached.set()
    assert not monitor.should_shutdown()
    active = False
    assert monitor.should_shutdown()


def test_sse_anchor_duplicates_interleaving_retention_and_corruption(
    tmp_path: Path,
) -> None:
    def event(sequence: int) -> EventEnvelope:
        return EventEnvelope(
            sequence=sequence,
            run_id="one",
            event_type="test",
            timestamp=datetime.now(UTC),
            payload={"text": "private evidence"},
        )

    records = [event(2), event(70)]
    records.append(records[-1])

    class Stream:
        @contextmanager
        def response(self, method, path, *, query, stream):
            assert stream and method == "GET"
            source = "".join(
                encode_sse(row) for row in records if row.sequence > query["after"]
            )

            class Idle(io.BytesIO):
                def readline(self, *args):
                    line = super().readline(*args)
                    if not line:
                        raise TimeoutError
                    return line

            yield Idle(source.encode())

    def page():
        return Cursor(tmp_path, "state", "one").page(Stream(), "/events", "one")

    batch, sequence, gap = page()
    assert [event.sequence for event in batch] == [2, 70]
    assert sequence == 70 and not gap
    cursor = Cursor(tmp_path, "state", "one")
    cursor.save(batch[-1])
    assert "private evidence" not in cursor.path.read_text()
    records.append(event(800))
    assert page() == ((records[-1],), 800, False)
    records[:] = [records[-1]]
    assert page() == (tuple(records), 800, True)
    cursor.path.write_bytes(b"not-json")
    assert page() == (tuple(records), 800, True)
    records[:] = [event(9).model_copy(update={"run_id": "two"})]
    with pytest.raises(ShellConnectionError, match="identity"):
        page()


@pytest.mark.parametrize(
    "host", ["localhost", "0.0.0.0", "example.org", "127.0.0.1@host"]
)
def test_local_never_sends_bearer_to_remote(host: str) -> None:
    with pytest.raises(ShellConnectionError):
        Transport(host, 82, secrets.token_urlsafe())


@pytest.mark.parametrize(
    "server",
    [
        "http://127.0.0.1",
        "https://user@server",
        "https://host/?token=x",
        "https://host:0",
        "https://host#fragment",
        "https://host\n",
    ],
)
def test_enterprise_rejects_untrusted_origin(server: str) -> None:
    with pytest.raises(ValueError):
        EnterpriseProfile(server, "tenant", "project", "dev")


def _remote() -> EnterpriseClient:
    profile = EnterpriseProfile("https://server.example", "tenant", "project", "dev")
    with pytest.raises(ValueError):
        EnterpriseClient(profile, secrets.token_urlsafe(32))
    client = EnterpriseClient(profile, "se1.tenant." + secrets.token_urlsafe(32))
    assert client._transport._tls is not None
    assert client._transport._tls.check_hostname
    assert client._transport._tls.verify_mode == ssl.CERT_REQUIRED
    return client


def test_enterprise_discovery_context_change_and_human_gate(monkeypatch) -> None:
    client = _remote()
    actor = {"id": "operator", "tenant_id": "tenant", "role": "owner", "agent_id": None}
    action = {
        "id": "a1",
        "agent_id": "agent",
        "fingerprint": "f" * 64,
        "arguments": {},
        "approvals": [],
        "initiator_id": "user",
        "decision": "REQUIRE_APPROVAL",
        "state": "PENDING_APPROVAL",
    }
    agent = {"id": "agent", "project": "project", "environment": "dev"}
    posts = []

    def api(method, path, *, body, query):
        if path == "/v1/me":
            return actor.copy()
        if path == "/openapi.json":
            return {
                "info": {"title": "Syndra Enterprise"},
                "paths": {
                    "/v1/actions/{action_id}/approvals": {"post": {}},
                    "/v1/actions/{action_id}": {"get": {}},
                    "/v1/agents/{agent_id}": {"get": {}},
                    "/other": {"get": {}},
                },
            }
        if path == "/v1/agents/agent":
            return agent.copy()
        if path == "/v1/actions/a1":
            return action.copy()
        assert method == "POST" and path == "/v1/actions/a1/approvals"
        posts.append(body)
        action["state"] = "READY"
        return action.copy()

    monkeypatch.setattr(client._transport, "json", api)
    assert client.reconnect().id == "operator"
    assert set(client.capabilities()) == {"action", "agent", "decide"}
    with pytest.raises(ShellConnectionError, match="unavailable"):
        client.read("billing")
    reviewed = client.read("action", "a1")
    agent["environment"] = "prod"
    with pytest.raises(ShellConnectionError, match="environment"):
        client.decide(reviewed, approve=True, reason="review")
    agent["environment"] = "dev"
    client.decide(reviewed, approve=True, reason="review")
    with pytest.raises(ShellConnectionError, match="changed"):
        client.decide(reviewed, approve=True, reason="review")
    assert posts == [{"decision": "approve", "reason": "review"}]
    actor["role"] = "service_agent"
    with pytest.raises(ShellConnectionError, match="mismatch"):
        client.read("action", "a1")
    assert client.stale and not client.capabilities()
    actor.update(role="owner", tenant_id="other")
    with pytest.raises(ShellConnectionError, match="mismatch"):
        client.reconnect()
    client.close()
