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
