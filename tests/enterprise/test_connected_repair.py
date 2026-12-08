"""Verify real connected repair through the normal application authorization path."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_control_plane import action, add_agent, client, network_app, success, tenants  # noqa: F401

from agentbus.enterprise.observations import load_observers
from agentbus.enterprise.sdk import receipt_integrity
from agentbus.execution.state_store import StateStore
from agentbus.repair.demo import demo_snapshot
from agentbus.repair.integration.postgres import PostgresApplication
from agentbus.repair.integration.reference import fixture
from agentbus.repair.integration.server import Principal, create_correction_app
from agentbus.repair.live.contracts import ConnectionManifest, Identity, RepairPolicy, now
from agentbus.repair.live.service import ConnectedRepairService
from agentbus.repair.service import RepairService


def test_connected_repair_observes_verified_access_and_later_refund(tenants, tmp_path, monkeypatch):
    (alpha, beta), settings = tenants
    identity = Identity(application="reference", tenant=uuid4().hex, environment="sandbox", configuration_revision="v1")
    domain = PostgresApplication(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"], identity)
    domain.migrate()
    domain.seed(fixture(identity))
    while domain.consume_outbox():
        pass
    writer, verifier = "disposable-" + uuid4().hex, "disposable-" + uuid4().hex
    monkeypatch.setenv("SYNDRA_REPAIR_TEST_DOMAIN_WRITER", writer)
    monkeypatch.setenv("SYNDRA_REPAIR_TEST_DOMAIN_VERIFIER", verifier)
    permissions = ["read", "approve", "repair", "verify", "revoke"]
    correction = create_correction_app(domain, [
        Principal("domain-writer", SecretStr(writer), frozenset(permissions)),
        Principal("domain-verifier", SecretStr(verifier), frozenset({"read", "verify"})),
    ], process_outbox=False)
    with network_app(correction) as target_url:
        manifest = ConnectionManifest(
            connection_id="reference", identity=identity,
            destination=target_url + "/syndra-correction/v1", approved_addresses=["127.0.0.1"],
            credential_ref="env:SYNDRA_REPAIR_TEST_DOMAIN_WRITER",
            revision=1, transport="disposable_loopback", permissions=permissions,
        )
        service = RepairService(tmp_path / "repair")
        case = service.create(demo_snapshot())
        runner = ConnectedRepairService(service, tmp_path, StateStore(tmp_path / "native-repair.sqlite3"))
        runner.configure(manifest)
        at = now()
        preview = runner.refresh_ids(case.summary.case_id, ["purchase-00000"], "reference", RepairPolicy(
            incident_start=at - timedelta(days=2), incident_end=at, maximum_age_seconds=300,
        ))
        requested = runner.create_plan(case.summary.case_id, preview["scan_id"], ["purchase-00000"], trusted=True)
        plan = requested["plan"]
        runner.approve(plan["plan_id"], plan["digest"])
        result = runner.execute(plan["plan_id"])
        assert result["counts"]["committed"] == result["counts"]["verification_pending"] == 1
        operation_id = result["outcomes"][0]["receipt"]["operation_id"]

        catalog = tmp_path / "repair-observers.json"
        row = {"tenant": alpha["tenant_id"], "kind": "repair", "name": "access", "revision": "v1",
               "repair": {**manifest.model_dump(mode="json"), "permissions": ["read", "verify"]}}
        catalog.write_text(json.dumps([row]), encoding="utf-8")
        with pytest.raises(ValueError, match="unavailable"):
            load_observers(str(catalog), preview=False)
        operation = "repair.access.verify"
        with network_app(replace(settings, observers=str(catalog))) as url:
            with client(url, alpha["credential"]["token"]) as owner:
                success(owner.post("/v1/policies", json={"rules": [{
                    "name": "Allow application proof", "effect": "ALLOW", "operation": operation, "resource": "repair:access",
                }]}), 201)
                agent, credential = add_agent(owner, operation)
                with client(url, credential["token"]) as workload:
                    def verify(key):
                        submitted = success(workload.post("/v1/actions/submit", json=action(
                            agent, operation, key, resource="repair:access", arguments={"operation_id": operation_id},
                        )))
                        return success(workload.post(f"/v1/actions/{submitted['id']}/execute"))

                    credential_too_broad = verify("broad-credential")
                    assert credential_too_broad["verification_state"] == "UNCERTAIN"

        row["repair"]["credential_ref"] = "env:SYNDRA_REPAIR_TEST_DOMAIN_VERIFIER"
        catalog.write_text(json.dumps([row]), encoding="utf-8")
        with network_app(replace(settings, observers=str(catalog))) as url:
            with client(url, credential["token"]) as workload, client(url, beta["credential"]["token"]) as other:
                pending = verify("awaiting-projection")
                assert pending["verification_state"] == "UNCERTAIN"
                assert pending["observation"]["status"] == "pending"
                domain.consume_outbox()
                observed = verify("projected-access")
                assert observed["verification_state"] == "VERIFIED_SUCCESS"
                assert domain.access("purchase-00000")["allowed"] and observed["observation"]["allowed"]
                endpoint = f"/v1/actions/{observed['id']}/receipt"
                assert receipt_integrity(success(workload.get(endpoint)))
                assert other.get(endpoint).status_code == 404
                assert "account_id" not in observed["observation"]
                domain.business_action("purchase-00000", "refund")
                domain.consume_outbox()
                assert verify("after-refund")["verification_state"] == "CONFLICT"
                assert not domain.access("purchase-00000")["allowed"]
