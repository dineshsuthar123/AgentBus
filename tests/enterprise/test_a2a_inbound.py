"""Independent A2A SDK and durable runtime qualification over TCP."""

from contextlib import aclosing, contextmanager
from dataclasses import replace
from hashlib import sha256
import json
import socket
import threading
import time

import pytest

anyio = pytest.importorskip("anyio")
uvicorn = pytest.importorskip("uvicorn")
httpx = pytest.importorskip("httpx")
psycopg = pytest.importorskip("psycopg")

from test_control_plane import add_agent, client, success, tenants  # noqa: F401

from agentbus.enterprise.a2a_inbound import OPERATION, RESOURCE
from agentbus.enterprise.app import create_app
from agentbus.enterprise.db import Database, scoped_transaction
from agentbus.enterprise.runtime.models import digest
from agentbus.enterprise.runtime.store import RuntimeStore
from agentbus.enterprise.runtime.worker import work_once


@contextmanager
def _peer(settings):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(replace(settings, a2a_public_endpoint=address + "/v1/a2a"))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield address
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive()


def _rpc(session, method, params, *, version="1.0"):
    return session.post(
        "/v1/a2a", headers={"A2A-Version": version},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    ).json()


def _submit(message_id, value, *, expected=None, immediate=True):
    return {
        "message": {
            "messageId": message_id, "role": "ROLE_USER",
            "parts": [{"data": {"document": value, "expected_sha256": expected or digest(value)}}],
        },
        "configuration": {"returnImmediately": immediate, "acceptedOutputModes": ["application/json"]},
    }


def test_official_a2a_sdk_scoped_runtime_deduplication_and_cancellation(tenants):
    pytest.importorskip("a2a")
    from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
    from a2a.types import CancelTaskRequest, GetTaskRequest, ListTasksRequest, SendMessageRequest, TaskState
    from google.protobuf.json_format import ParseDict

    (alpha, beta), settings = tenants
    owner_token = alpha["credential"]["token"]
    tenant_id = alpha["tenant_id"]
    stored = {}
    trace_id = "b2cc013aaab44d41ad2d6abce95cbe04"
    with _peer(settings) as endpoint:
        with client(endpoint, owner_token) as owner, client(endpoint, beta["credential"]["token"]) as outsider:
            agent_id, first = add_agent(owner, OPERATION)
            _, second = add_agent(owner, OPERATION)
            _, foreign = add_agent(outsider, OPERATION)
            _, no_capability = add_agent(owner)
            base = {"name": "Permit digest", "operation": OPERATION, "resource": RESOURCE}
            governed = {**base, "effect": "REQUIRE_ADDITIONAL_VERIFICATION"}

            with client(endpoint, first["token"]) as agent:
                denied = _rpc(agent, "SendMessage", _submit("initially-denied", {"one": 1}))
                assert denied["error"]["code"] == -32004
            assert success(owner.get("/v1/runtime/jobs"))["items"] == []

            success(owner.post("/v1/policies", json={"rules": [governed]}), 201)

            with client(endpoint, no_capability["token"]) as agent:
                assert _rpc(agent, "SendMessage", _submit("no-capability", {}))["error"]["code"] == -32004

            with client(endpoint, first["token"]) as workload:
                forged_key = "a2a:" + sha256(b"good-message").hexdigest()
                forged = workload.post("/v1/runtime/jobs", json={
                    "kind": "digest.verify.v1", "idempotency_key": forged_key,
                    "payload": {"document": "forged", "expected_sha256": digest("forged")},
                })
                assert forged.status_code == 422
                assert forged.json()["detail"] == "RESERVED_JOB_IDEMPOTENCY_NAMESPACE"
                bad_version = _rpc(workload, "GetTask", {"id": "missing"}, version="0.3")
                assert bad_version["error"]["code"] == -32009

            async def use_official_sdk() -> None:
                async with httpx.AsyncClient(
                    headers={"Authorization": "Bearer " + first["token"],
                             "traceparent": f"00-{trace_id}-008aa065a7b56a68-01"}, timeout=10, trust_env=False,
                ) as http:
                    card = await A2ACardResolver(http, endpoint).get_agent_card()
                    assert card.supported_interfaces[0].url == endpoint + "/v1/a2a"
                    assert card.supported_interfaces[0].protocol_version == "1.0"
                    a2a = ClientFactory(ClientConfig(
                        streaming=False, polling=True, httpx_client=http, supported_protocol_bindings=["JSONRPC"],
                    )).create(card)

                    async def send(payload):
                        result = [
                            event async for event in a2a.send_message(ParseDict(payload, SendMessageRequest()))
                        ]
                        assert len(result) == 1
                        return result[0].task

                    value = {"local fixture": ["one", "two"]}
                    task = await send(_submit("good-message", value))
                    assert task.status.state == TaskState.TASK_STATE_SUBMITTED
                    queued = await send(_submit("cancel-me", {"cancel": True}))
                    cancelled = await a2a.cancel_task(CancelTaskRequest(id=queued.id))
                    assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
                    assert (await a2a.cancel_task(CancelTaskRequest(id=queued.id))).id == queued.id
                    same = await send(_submit("good-message", value))
                    assert same.id == task.id and same.context_id == task.context_id
                    listed = await a2a.list_tasks(ListTasksRequest(page_size=1))
                    assert list(listed.tasks)[0].id == queued.id
                    assert listed.next_page_token and listed.total_size == 2
                    next_page = await a2a.list_tasks(ListTasksRequest(page_size=1, page_token=listed.next_page_token))
                    assert list(next_page.tasks)[0].id == task.id and next_page.next_page_token == ""
                    assert not next_page.tasks[0].artifacts

                    database = Database(settings.dsn, max_size=2)
                    database.open()
                    try:
                        assert work_once(RuntimeStore(database), tenant_id, "official-a2a-worker", 20)
                        assert not work_once(RuntimeStore(database), tenant_id, "official-a2a-worker", 20)
                    finally:
                        database.close()

                    with psycopg.connect(settings.dsn, autocommit=True) as service:
                        with scoped_transaction(service, tenant_id):
                            marker = service.execute(
                                "SELECT traceparent FROM runtime_jobs WHERE id = %s", (task.id,),
                            ).fetchone()[0]
                        with scoped_transaction(service, beta["tenant_id"]):
                            assert not service.execute("SELECT 1 FROM a2a_runtime_tasks").fetchall()
                    assert marker.split("-")[1] == trace_id
                    observed = await a2a.get_task(GetTaskRequest(id=task.id))
                    assert observed.status.state == TaskState.TASK_STATE_COMPLETED
                    assert observed.artifacts[0].parts[0].data.struct_value["observed_sha256"] == digest(value)
                    listed = await a2a.list_tasks(ListTasksRequest(context_id=task.context_id, include_artifacts=True))
                    assert listed.tasks[0].artifacts and listed.total_size == 1
                    stored.update(task=observed.id, context=observed.context_id, request=_submit("good-message", value))

            anyio.run(use_official_sdk)

            with client(endpoint, second["token"]) as different_agent, client(endpoint, foreign["token"]) as different_tenant:
                for unrelated in (different_agent, different_tenant):
                    assert _rpc(unrelated, "GetTask", {"id": stored["task"]})["error"]["code"] == -32001
                    assert _rpc(unrelated, "CancelTask", {"id": stored["task"]})["error"]["code"] == -32001
                    assert _rpc(unrelated, "ListTasks", {})["result"]["totalSize"] == 0

            with client(endpoint, first["token"]) as workload:
                modified = _rpc(workload, "SendMessage", _submit("good-message", {"different": True}))
                assert modified["error"]["code"] == -32602
                assert _rpc(workload, "CancelTask", {"id": stored["task"]})["error"]["code"] == -32002
                assert _rpc(workload, "SendStreamingMessage", {})["error"]["code"] == -32602

            events = success(owner.get("/v1/audit"))["items"]
            submissions = [row for row in events if row["kind"] == "a2a.task.submitted"]
            assert len(submissions) == 2
            assert all("local fixture" not in str(row) for row in submissions)

    with _peer(settings) as restarted, client(restarted, first["token"]) as workload, client(restarted, owner_token) as owner:
        recovered = _rpc(workload, "GetTask", {"id": stored["task"]})["result"]
        assert recovered["contextId"] == stored["context"] and recovered["status"]["state"] == "TASK_STATE_COMPLETED"
        success(owner.post("/v1/policies", json={"rules": [{**base, "effect": "DENY"}]}), 201)
        assert _rpc(workload, "SendMessage", stored["request"])["error"]["code"] == -32004
        success(owner.delete(f"/v1/agents/{agent_id}/credentials/{first['id']}"), 204)
        with httpx.Client(base_url=restarted, trust_env=False, headers={"Authorization": "Bearer " + first["token"]}) as http:
            expired = http.post(
                "/v1/a2a", headers={"A2A-Version": "1.0"},
                json={"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": stored["task"]}},
            )
        assert expired.status_code == 401 and expired.headers["www-authenticate"] == "Bearer"


def test_blocking_a2a_send_returns_native_result_or_recoverable_deadline(tenants, monkeypatch):
    from agentbus.enterprise import a2a_inbound

    (tenant, _), settings = tenants
    tenant_id = tenant["tenant_id"]
    with _peer(settings) as address, client(address, tenant["credential"]["token"]) as owner:
        _, credential = add_agent(owner, OPERATION)
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Allow bounded digest", "operation": OPERATION,
            "resource": RESOURCE, "effect": "ALLOW",
        }]}), 201)
        database = Database(settings.dsn, max_size=2)
        database.open()
        try:
            handled = threading.Event()
            stop = threading.Event()

            def claim_and_complete():
                while not stop.wait(0.05):
                    if work_once(RuntimeStore(database), tenant_id, "blocking-a2a-worker", 20):
                        handled.set()
                        return

            worker = threading.Thread(target=claim_and_complete, daemon=True)
            worker.start()
            try:
                with client(address, credential["token"]) as agent:
                    response = _rpc(agent, "SendMessage", _submit("blocking", {"kind": "fixture"}, immediate=False))
                    task = response["result"]["task"]
                    assert handled.is_set() and task["status"]["state"] == "TASK_STATE_COMPLETED"
                    assert task["artifacts"][0]["parts"][0]["data"]["match"]
            finally:
                stop.set()
                worker.join(timeout=5)
                assert not worker.is_alive()

            monkeypatch.setattr(a2a_inbound, "_WAIT_SECONDS", 0.1)
            with client(address, credential["token"]) as agent:
                request = _submit("timed-out-client", {"value": 1}, immediate=False)
                interrupted = _rpc(agent, "SendMessage", request)
                reason = interrupted["error"]["data"][0]
                task_id = reason["metadata"]["taskId"]
                assert reason["reason"] == "TASK_WAIT_INTERRUPTED"
                assert _rpc(agent, "GetTask", {"id": task_id})["result"]["status"]["state"] == "TASK_STATE_SUBMITTED"
                assert work_once(RuntimeStore(database), tenant_id, "blocking-a2a-worker", 20)
                assert _rpc(agent, "SendMessage", request)["result"]["task"]["id"] == task_id
        finally:
            database.close()


def test_official_a2a_sdk_send_and_subscription_follow_durable_events_in_order(tenants):
    pytest.importorskip("a2a")
    from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
    from a2a.types import CancelTaskRequest, GetTaskRequest, SendMessageRequest, SubscribeToTaskRequest, TaskState
    from google.protobuf.json_format import ParseDict

    (tenant, _), settings = tenants
    with _peer(settings) as endpoint, client(endpoint, tenant["credential"]["token"]) as owner:
        _, credential = add_agent(owner, OPERATION)
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Permit streamed digest", "operation": OPERATION, "resource": RESOURCE, "effect": "ALLOW",
        }]}), 201)

        async def scenario():
            async with httpx.AsyncClient(
                headers={"Authorization": "Bearer " + credential["token"]}, timeout=12, trust_env=False,
            ) as http:
                card = await A2ACardResolver(http, endpoint).get_agent_card()
                assert card.capabilities.streaming
                sdk = ClientFactory(ClientConfig(
                    streaming=True, httpx_client=http, supported_protocol_bindings=["JSONRPC"],
                )).create(card)

                def submission(msg_id, value):
                    return ParseDict(_submit(msg_id, value), SendMessageRequest())

                database = Database(settings.dsn, max_size=2)
                database.open()
                try:
                    value = {"threshold": 2.0, "enabled": True}
                    original = submission("stream-proof", value)
                    async with aclosing(sdk.send_message(original)) as outgoing:
                        initial = (await anext(outgoing)).task
                        assert initial.status.state == TaskState.TASK_STATE_SUBMITTED
                        async with aclosing(sdk.subscribe(SubscribeToTaskRequest(id=initial.id))) as attached:
                            snapshot = (await anext(attached)).task
                            assert snapshot == initial
                            completed = await anyio.to_thread.run_sync(
                                work_once, RuntimeStore(database), tenant["tenant_id"], "a2a-sse-worker", 20,
                            )
                            assert completed
                            emitted = [event async for event in outgoing]
                            subscribed = [event async for event in attached]

                    assert emitted == subscribed
                    assert [event.WhichOneof("payload") for event in emitted] == [
                        "status_update", "artifact_update", "status_update",
                    ]
                    assert emitted[0].status_update.status.state == TaskState.TASK_STATE_WORKING
                    artifact = emitted[1].artifact_update
                    assert artifact.task_id == initial.id and artifact.last_chunk
                    assert artifact.artifact.parts[0].data.struct_value["observed_sha256"] == digest(value)
                    assert emitted[2].status_update.status.state == TaskState.TASK_STATE_COMPLETED
                    replayed = [event async for event in sdk.send_message(original)]
                    assert len(replayed) == 1 and replayed[0].task.id == initial.id
                    assert replayed[0].task.status.state == TaskState.TASK_STATE_COMPLETED

                    async with aclosing(sdk.send_message(submission("stream-cancel", "wait"))) as cancel_stream:
                        queued = (await anext(cancel_stream)).task
                        canceled = await sdk.cancel_task(CancelTaskRequest(id=queued.id))
                        assert canceled.status.state == TaskState.TASK_STATE_CANCELED
                        final = [event async for event in cancel_stream]
                        assert len(final) == 1 and final[0].status_update.status.state == TaskState.TASK_STATE_CANCELED

                    async with aclosing(sdk.send_message(submission("stream-detach", True))) as detachable:
                        detached = (await anext(detachable)).task.id
                    assert (await sdk.get_task(GetTaskRequest(id=detached))).status.state == TaskState.TASK_STATE_SUBMITTED
                    assert await anyio.to_thread.run_sync(
                        work_once, RuntimeStore(database), tenant["tenant_id"], "a2a-sse-worker", 20,
                    )
                    assert (await sdk.get_task(GetTaskRequest(id=detached))).status.state == TaskState.TASK_STATE_COMPLETED
                    return initial.id
                finally:
                    database.close()

        terminal_id = anyio.run(scenario)
        with client(endpoint, credential["token"]) as agent:
            assert _rpc(agent, "SubscribeToTask", {"id": terminal_id})["error"]["code"] == -32004


def _subscribe(http, task_id):
    return http.stream(
        "POST", "/v1/a2a", headers={"A2A-Version": "1.0", "Accept": "text/event-stream"},
        json={"jsonrpc": "2.0", "id": "observation", "method": "SubscribeToTask", "params": {"id": task_id}},
    )


def _stream_documents(response):
    for line in response.iter_lines():
        if line.startswith("data: "):
            yield json.loads(line.removeprefix("data: "))


def test_stream_cutoff_live_revocation_and_exact_ownership(tenants, monkeypatch):
    from agentbus.enterprise import a2a_inbound

    monkeypatch.setattr(a2a_inbound, "_STREAM_SECONDS", 1.0)
    monkeypatch.setattr(a2a_inbound, "_STREAM_POLL_SECONDS", 0.05)
    (tenant, other), settings = tenants
    with _peer(settings) as endpoint, client(endpoint, tenant["credential"]["token"]) as owner:
        agent_id, credential = add_agent(owner, OPERATION)
        _, sibling = add_agent(owner, OPERATION)
        with client(endpoint, other["credential"]["token"]) as other_owner:
            _, foreign = add_agent(other_owner, OPERATION)
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Permit scoped test observation", "operation": OPERATION,
            "resource": RESOURCE, "effect": "ALLOW",
        }]}), 201)
        with client(endpoint, credential["token"]) as workload:
            task = _rpc(workload, "SendMessage", _submit("scoped-observation", {"private": "fixture"}))["result"]["task"]
            task_id = task["id"]
            for different in (sibling, foreign):
                with client(endpoint, different["token"]) as unrelated:
                    assert _rpc(unrelated, "SubscribeToTask", {"id": task_id})["error"]["code"] == -32001
            with _subscribe(workload, task_id) as expiring:
                docs = list(_stream_documents(expiring))
                assert docs[0]["result"]["task"]["id"] == task_id
                assert docs[-1]["error"]["data"][0]["reason"] == "TASK_STREAM_EXPIRED"
            assert _rpc(workload, "GetTask", {"id": task_id})["result"]["status"]["state"] == "TASK_STATE_SUBMITTED"
            monkeypatch.setattr(a2a_inbound, "_STREAM_SECONDS", 5.0)
            with _subscribe(workload, task_id) as revoked:
                docs = _stream_documents(revoked)
                assert next(docs)["result"]["task"]["id"] == task_id
                success(owner.delete(f"/v1/agents/{agent_id}/credentials/{credential['id']}"), 204)
                error, = list(docs)
                assert error["error"]["code"] == -32004 and "result" not in error
            persisted = success(owner.get(f"/v1/runtime/jobs/{task_id}"))
            assert persisted["status"] == "queued" and not persisted["cancel_requested"]
