"""Use the independent A2A Python server for a governed JSON-RPC exchange."""

from hashlib import sha256

import pytest

from test_control_plane import add_agent, add_member, client, network_app, success, tenants  # noqa: F401

from agentbus.enterprise.a2a import A2ASendError, GovernedA2AClient, OPERATION
from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.gateway.wire import json_bytes
from agentbus.enterprise.sdk import ControlPlaneClient, ControlPlaneError, receipt_integrity


def test_official_a2a_peer_is_gated_by_approval_and_records_only_hashes(tenants):
    pytest.importorskip("a2a")
    from a2a.helpers import get_message_text, new_text_message
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.request_handlers.default_request_handler_v2 import DefaultRequestHandlerV2
    from a2a.server.routes import create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
    from starlette.applications import Starlette

    received = []

    class Peer(AgentExecutor):
        async def execute(self, context, event_queue):
            text = get_message_text(context.message)
            received.append(text)
            await event_queue.enqueue_event(new_text_message("Received the approved message."))

        async def cancel(self, context, event_queue):
            raise AssertionError("The test sends a single non-streaming message")

    handler = DefaultRequestHandlerV2(Peer(), InMemoryTaskStore(), AgentCard(
        name="Independent A2A peer", description="Acceptance fixture", version="1",
        capabilities=AgentCapabilities(), default_input_modes=["text/plain"], default_output_modes=["text/plain"],
        supported_interfaces=[AgentInterface(url="http://127.0.0.1/rpc", protocol_binding="JSONRPC", protocol_version="1.0")],
        skills=[AgentSkill(id="acknowledge", name="Acknowledge", description="Confirm receipt", tags=["test"])],
    ))
    app = Starlette(routes=create_jsonrpc_routes(handler, "/rpc"))
    (alpha, beta), settings = tenants
    private_message = "synthetic private message for the A2A peer"
    with network_app(app) as peer_url, network_app(settings) as syndra_url:
        with client(syndra_url, alpha["credential"]["token"]) as owner, client(syndra_url, beta["credential"]["token"]) as foreign:
            reviewer = add_member(owner, "reviewer", "approver")
            agent, credential = add_agent(owner, OPERATION)
            success(owner.post("/v1/policies", json={"rules": [{
                "name": "Approve A2A dispatch", "effect": "REQUIRE_APPROVAL", "operation": OPERATION,
                "resource": "a2a:approved-peer", "approval_stages": [{"role": "approver"}],
            }]}), 201)
            control = ControlPlaneClient(syndra_url, credential["token"])
            a2a = GovernedA2AClient(control, agent, "approved-peer", peer_url + "/rpc")
            with pytest.raises(A2ASendError) as gated:
                a2a.send_message(private_message, idempotency_key="a2a-proof")
            assert gated.value.state == "PENDING_APPROVAL" and not received
            action_id = gated.value.action_id
            with client(syndra_url, reviewer) as approver:
                success(approver.post(f"/v1/actions/{action_id}/approvals", json={"decision": "approve"}))
            with pytest.raises(ControlPlaneError) as modified:
                a2a.send_message("changed after approval", idempotency_key="a2a-proof")
            assert modified.value.status == 409 and not received

            reply = a2a.send_message(private_message, idempotency_key="a2a-proof")
            assert reply.action_id == action_id and received == [private_message]
            assert reply.payload["message"]["parts"][0]["text"] == "Received the approved message."
            assert private_message not in str(control.inspect(action_id))
            evidence = control.receipt(action_id)
            assert receipt_integrity(evidence)
            assert evidence["receipt"]["verification_state"] == "UNVERIFIABLE"
            assert evidence["receipt"]["reported_result"] == {"digest": digest_json({
                "source": "a2a.jsonrpc", "response": "message",
                "response_sha256": sha256(json_bytes(reply.payload, sort_keys=True)).hexdigest(),
            })}
            assert "Received the approved message." not in str(evidence)
            assert foreign.get(f"/v1/actions/{action_id}/receipt").status_code == 404
            with pytest.raises(A2ASendError) as replay:
                a2a.send_message(private_message, idempotency_key="a2a-proof")
            assert replay.value.state == "COMPLETED" and received == [private_message]


def test_governed_remote_status_cancel_and_uncertain_interruption(tenants):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    from agentbus.enterprise.a2a import CANCEL_TASK_OPERATION, GET_TASK_OPERATION

    (tenant, _), settings = tenants
    peer = FastAPI()
    calls = []
    peer_state = "TASK_STATE_WORKING"
    target = "reviewed-task"

    @peer.post("/rpc")
    async def remote(request: Request):
        nonlocal peer_state
        body = await request.json()
        if request.headers.get("authorization") != "Bearer upstream-task-credential":
            return JSONResponse({"error": "Upstream credential missing"}, status_code=401)
        method = body["method"]
        task_id = body["params"]["id"]
        calls.append((method, task_id))
        if method == "CancelTask":
            peer_state = "TASK_STATE_CANCELED"
            if task_id == "interrupted-task":
                return JSONResponse({"error": "Response unavailable"}, status_code=503)
        return {
            "jsonrpc": "2.0", "id": body["id"],
            "result": {"id": task_id, "status": {"state": peer_state}},
        }

    with network_app(peer) as upstream, network_app(settings) as endpoint:
        with client(endpoint, tenant["credential"]["token"]) as owner:
            approver_token = add_member(owner, "approver", "approver")
            agent, credential = add_agent(owner, GET_TASK_OPERATION, CANCEL_TASK_OPERATION, OPERATION)
            success(owner.post("/v1/policies", json={"rules": [
                {"name": "Read a reviewed task", "operation": GET_TASK_OPERATION, "effect": "ALLOW",
                 "resource": "a2a:reviewed:task:" + target},
                {"name": "Approve task cancellation", "operation": CANCEL_TASK_OPERATION,
                 "effect": "REQUIRE_APPROVAL", "resource": "a2a:reviewed:task:" + target,
                 "approval_stages": [{"role": "approver"}]},
                {"name": "Test tracked interruption", "operation": CANCEL_TASK_OPERATION, "effect": "ALLOW",
                 "resource": "a2a:reviewed:task:interrupted-task"},
            ]}), 201)
            control = ControlPlaneClient(endpoint, credential["token"])
            governed = GovernedA2AClient(control, agent, "reviewed", upstream + "/rpc", "upstream-task-credential")

            with pytest.raises(A2ASendError) as forbidden:
                governed.get_task("unreviewed-task", idempotency_key="unreviewed-status")
            assert forbidden.value.state == "DENIED" and not calls

            observed = governed.get_task(target, idempotency_key="reviewed-status")
            assert observed.payload["task"]["status"]["state"] == "TASK_STATE_WORKING"
            assert calls == [("GetTask", target)]
            with pytest.raises(A2ASendError) as pending:
                governed.cancel_task(target, idempotency_key="reviewed-cancel")
            assert pending.value.state == "PENDING_APPROVAL"
            assert calls == [("GetTask", target)]
            with client(endpoint, approver_token) as reviewer:
                success(reviewer.post(f"/v1/actions/{pending.value.action_id}/approvals", json={
                    "decision": "approve",
                }))
            cancelled = governed.cancel_task(target, idempotency_key="reviewed-cancel")
            assert cancelled.payload["task"]["status"]["state"] == "TASK_STATE_CANCELED"
            assert control.receipt(cancelled.action_id)["receipt"]["verification_state"] == "UNVERIFIABLE"

            with pytest.raises(A2ASendError) as interrupted:
                governed.cancel_task("interrupted-task", idempotency_key="interrupted-cancel")
            assert interrupted.value.state == "UNCERTAIN"
            with pytest.raises(A2ASendError) as replay:
                governed.cancel_task("interrupted-task", idempotency_key="interrupted-cancel")
            assert replay.value.state == "COMPLETED"
            assert control.receipt(interrupted.value.action_id)["receipt"]["verification_state"] == "UNCERTAIN"
            assert calls == [("GetTask", target), ("CancelTask", target), ("CancelTask", "interrupted-task")]
