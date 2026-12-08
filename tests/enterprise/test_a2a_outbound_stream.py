"""Qualify governed outbound A2A streaming through actual TCP entry points."""
from dataclasses import replace
from hashlib import sha256
from threading import Event

import anyio
import pytest

from test_control_plane import add_agent, add_member, client, network_app, success, tenants  # noqa: F401

from agentbus.enterprise import a2a
from agentbus.enterprise.a2a import (
    GET_TASK_OPERATION,
    STREAM_OPERATION,
    SUBSCRIBE_OPERATION,
    A2ADelegation,
    A2ASendError,
    GovernedA2AClient,
)
from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.gateway.wire import json_bytes
from agentbus.enterprise.sdk import ControlPlaneClient, ControlPlaneError, receipt_integrity

_PEER = "reviewed-stream-peer"
_CREDENTIAL = "fixture-peer-bearer"
_REMOTE_TENANT = "peer-fixture"
_TEXT = "Synthetic private outbound A2A request"


def binding(tenant, agent_id, endpoint):
    return A2ADelegation(
        tenant_id=tenant, agent_id=agent_id, peer=_PEER, endpoint=endpoint, revision="reviewed-r1",
        operations=frozenset({STREAM_OPERATION, SUBSCRIBE_OPERATION}), bearer=_CREDENTIAL, remote_tenant=_REMOTE_TENANT,
    )


def client_for(control, delegation):
    return GovernedA2AClient(control, delegation.agent_id, delegation.peer, delegation.endpoint, delegation=delegation)


def test_official_peer_stream_and_task_subscription_have_distinct_permits(tenants):
    pytest.importorskip("a2a")
    from a2a.helpers import get_message_text, new_task, new_text_message, new_text_part
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.request_handlers.default_request_handler_v2 import DefaultRequestHandlerV2
    from a2a.server.routes import create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
    from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, TaskState
    from starlette.applications import Starlette
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    release = Event()
    received = []
    traffic = []

    class Peer(AgentExecutor):
        async def execute(self, context, event_queue):
            text = get_message_text(context.message)
            received.append((context.message.message_id, text))
            if text == "direct response":
                await event_queue.enqueue_event(new_text_message("Direct peer output", context_id=context.context_id))
                return
            await event_queue.enqueue_event(new_task(context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED))
            updater = TaskUpdater(event_queue, context.task_id, context.context_id)
            await updater.start_work()
            with anyio.fail_after(8):
                while not release.is_set():
                    await anyio.sleep(0.02)
            await updater.add_artifact([new_text_part("Private peer artifact")], last_chunk=True)
            await updater.complete()

        async def cancel(self, context, event_queue):
            raise AssertionError("A detached stream must never send an implicit CancelTask")

    server = Starlette(routes=create_jsonrpc_routes(DefaultRequestHandlerV2(Peer(), InMemoryTaskStore(), AgentCard(
        name="Independent A2A streaming peer", description="Acceptance fixture", version="1",
        capabilities=AgentCapabilities(streaming=True), default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        supported_interfaces=[AgentInterface(url="http://127.0.0.1/rpc", protocol_binding="JSONRPC", protocol_version="1.0")],
        skills=[AgentSkill(id="receive", name="Receive", description="Receive a scoped request", tags=["fixture"])],
    )), "/rpc"))

    async def verify_scope(request, call_next):
        document = await request.json()
        traffic.append((document["method"], request.headers.get("a2a-version"), document["params"].get("tenant")))
        if request.headers.get("authorization") != "Bearer " + _CREDENTIAL or document["params"].get("tenant") != _REMOTE_TENANT:
            return JSONResponse({"detail": "Peer scope denied"}, status_code=401)
        return await call_next(request)

    server.add_middleware(BaseHTTPMiddleware, dispatch=verify_scope)
    (alpha, beta), settings = tenants
    with network_app(server) as peer_url, network_app(settings) as control_url:
        with (
            client(control_url, alpha["credential"]["token"]) as owner,
            client(control_url, beta["credential"]["token"]) as outsider,
        ):
            approver = add_member(owner, "reviewer", "approver")
            agent_id, local = add_agent(owner, STREAM_OPERATION, SUBSCRIBE_OPERATION, GET_TASK_OPERATION)
            delegation = binding(alpha["tenant_id"], agent_id, peer_url + "/rpc")
            control = ControlPlaneClient(control_url, local["token"])
            governed = client_for(control, delegation)
            success(owner.post("/v1/policies", json={"rules": [
                {"name": "Approve a streamed message", "effect": "REQUIRE_APPROVAL", "operation": STREAM_OPERATION,
                 "resource": f"a2a:{_PEER}", "approval_stages": [{"role": "approver"}]},
                {"name": "Observe one peer task", "effect": "ALLOW", "operation": SUBSCRIBE_OPERATION,
                 "resource_prefix": f"a2a:{_PEER}:task:"},
            ]}), 201)

            async def scenario():
                wrong_tenant = client_for(control, replace(delegation, tenant_id=beta["tenant_id"]))
                with pytest.raises(ValueError, match="current workload"):
                    async with wrong_tenant.stream_message(_TEXT, idempotency_key="wrong-tenant"):
                        pytest.fail("A binding must match the authenticated workload tenant")
                with pytest.raises(A2ASendError) as pending:
                    async with governed.stream_message(_TEXT, idempotency_key="stream-approved"):
                        pytest.fail("A pending approval must never reach the peer")
                assert pending.value.state == "PENDING_APPROVAL" and not traffic
                action_id = pending.value.action_id
                with client(control_url, approver) as reviewer:
                    success(reviewer.post(f"/v1/actions/{action_id}/approvals", json={"decision": "approve"}))
                for changed, message in ((governed, "different request"), (
                    client_for(control, replace(delegation, revision="reviewed-r2")), _TEXT,
                )):
                    with pytest.raises(ControlPlaneError) as mismatch:
                        async with changed.stream_message(message, idempotency_key="stream-approved"):
                            pytest.fail("The dispatch binding was changed")
                    assert mismatch.value.status == 409 and not traffic

                try:
                    async with governed.stream_message(_TEXT, idempotency_key="stream-approved") as outbound:
                        assert outbound.action_id == action_id
                        initial = await anext(outbound.events)
                        task_id = initial["task"]["id"]
                        with pytest.raises(A2ASendError) as replay:
                            async with governed.stream_message(_TEXT, idempotency_key="stream-approved"):
                                pytest.fail("A concurrent retry must never reach the peer")
                        assert replay.value.state == "DISPATCHED"
                        async with governed.subscribe_task(task_id, idempotency_key="observe-task") as attached:
                            assert attached.action_id != outbound.action_id
                            snapshot = await anext(attached.events)
                            assert snapshot["task"]["id"] == task_id
                            release.set()
                            attachment = [snapshot, *[event async for event in attached.events]]
                        events = [initial, *[event async for event in outbound.events]]
                finally:
                    release.set()

                assert received == [(action_id, _TEXT)]
                assert traffic == [("SendStreamingMessage", "1.0", _REMOTE_TENANT),
                                   ("SubscribeToTask", "1.0", _REMOTE_TENANT)]
                assert [next(iter(event)) for event in events] == ["task", "statusUpdate", "artifactUpdate", "statusUpdate"]
                assert events[2]["artifactUpdate"]["artifact"]["parts"] == [{"text": "Private peer artifact"}]
                assert events[-1]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"
                assert attachment[-2:] == events[-2:]
                evidence = control.receipt(action_id)
                assert receipt_integrity(evidence)
                assert evidence["receipt"]["verification_state"] == "UNVERIFIABLE"
                assert evidence["receipt"]["reported_result"] == {"digest": digest_json({
                    "source": "a2a.jsonrpc.sse", "response": "TASK_STATE_COMPLETED", "event_count": len(events),
                    "response_sha256": sha256(b"".join(json_bytes(event, sort_keys=True) + b"\n" for event in events)).hexdigest(),
                })}
                assert control.receipt(attached.action_id)["receipt"]["verification_state"] == "UNVERIFIABLE"
                assert local["token"] not in repr(governed) and _CREDENTIAL not in repr(governed)
                assert _TEXT not in str(control.inspect(action_id))
                assert "Private peer artifact" not in str(evidence)
                assert outsider.get(f"/v1/actions/{action_id}/receipt").status_code == 404
                actions = success(owner.get("/v1/audit", params={"limit": 100}))["items"]
                permits = [event["target_id"] for event in actions if event["kind"] == "action.dispatch_permitted"]
                assert sorted(permits) == sorted((action_id, attached.action_id))

                with pytest.raises(ValueError, match="outside the reviewed"):
                    governed.get_task(task_id, idempotency_key="out-of-delegation")
                assert len(traffic) == 2

                with pytest.raises(A2ASendError) as direct_pending:
                    async with governed.stream_message("direct response", idempotency_key="direct"):
                        pytest.fail("A new message needs a new approval")
                direct_id = direct_pending.value.action_id
                with client(control_url, approver) as reviewer:
                    success(reviewer.post(f"/v1/actions/{direct_id}/approvals", json={"decision": "approve"}))
                async with governed.stream_message("direct response", idempotency_key="direct") as direct:
                    replies = [event async for event in direct.events]
                assert len(replies) == 1 and replies[0]["message"]["parts"] == [{"text": "Direct peer output"}]
                assert control.receipt(direct_id)["receipt"]["verification_state"] == "UNVERIFIABLE"

            anyio.run(scenario)


@pytest.mark.parametrize("fault", ("premature_eof", "different_task", "deadline", "detach"))
def test_ambiguous_stream_preserves_uncertainty_without_resending(tenants, monkeypatch, fault):
    from fastapi import FastAPI, Request
    from fastapi.responses import StreamingResponse

    (tenant, _), settings = tenants
    calls = []
    app = FastAPI()
    if fault == "deadline":
        # Leave room for TCP setup on Windows before deliberately stalling mid-stream.
        monkeypatch.setattr(a2a, "STREAM_SECONDS", 2.0)

    @app.post("/rpc")
    async def rpc(request: Request):
        document = await request.json()
        calls.append(document["id"])
        assert request.headers["authorization"] == "Bearer " + _CREDENTIAL
        assert document["params"]["tenant"] == _REMOTE_TENANT

        def frame(result):
            return b"data: " + json_bytes({"jsonrpc": "2.0", "id": document["id"], "result": result}) + b"\n\n"

        async def chunks():
            yield frame({"task": {"id": "task-one", "contextId": "context", "status": {"state": "TASK_STATE_WORKING"}}})
            if fault == "different_task":
                yield frame({"statusUpdate": {"taskId": "unrelated", "contextId": "context",
                                              "status": {"state": "TASK_STATE_COMPLETED"}}})
            if fault == "deadline":
                await anyio.sleep(3)
            if fault == "detach":
                await anyio.sleep(1)

        return StreamingResponse(chunks(), media_type="text/event-stream")

    with network_app(app) as peer_url, network_app(settings) as control_url:
        with client(control_url, tenant["credential"]["token"]) as owner:
            agent_id, cred = add_agent(owner, STREAM_OPERATION)
            control = ControlPlaneClient(control_url, cred["token"])
            governed = client_for(control, binding(tenant["tenant_id"], agent_id, peer_url + "/rpc"))
            success(owner.post("/v1/policies", json={"rules": [
                {"name": "Permit stream", "effect": "ALLOW", "operation": STREAM_OPERATION, "resource": f"a2a:{_PEER}"},
            ]}), 201)

            async def scenario():
                action_id = None
                if fault == "detach":
                    with anyio.CancelScope() as scope:
                        async with governed.stream_message(_TEXT, idempotency_key=fault) as stream:
                            action_id = stream.action_id
                            assert (await anext(stream.events))["task"]["id"] == "task-one"
                            scope.cancel()
                            await anyio.sleep(0)
                else:
                    with pytest.raises(A2ASendError) as interrupted:
                        async with governed.stream_message(_TEXT, idempotency_key=fault) as stream:
                            action_id = stream.action_id
                            assert (await anext(stream.events))["task"]["id"] == "task-one"
                            await anext(stream.events)
                    assert interrupted.value.state == "UNCERTAIN"
                    assert interrupted.value.action_id == action_id
                assert action_id is not None
                evidence = control.receipt(action_id)
                assert receipt_integrity(evidence)
                assert evidence["receipt"]["verification_state"] == "UNCERTAIN"
                with pytest.raises(A2ASendError) as replay:
                    async with governed.stream_message(_TEXT, idempotency_key=fault):
                        pytest.fail("An ambiguous dispatch must never be replayed")
                assert replay.value.state == "COMPLETED" and calls == [action_id]

            anyio.run(scenario)
