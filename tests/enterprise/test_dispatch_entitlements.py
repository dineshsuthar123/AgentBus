"""Verify subscription limits and metering through real restricted PostgreSQL transactions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os

import psycopg
from psycopg.rows import dict_row

from test_control_plane import action, add_agent, client, network_app, success, tenants  # noqa: F401

from agentbus.enterprise.billing import configure_subscription
from agentbus.enterprise.db import scoped_transaction


def test_subscription_blocks_expired_trials_and_meters_winning_dispatch(tenants):
    (alpha, beta), settings = tenants
    tenant = alpha["tenant_id"]
    admin_dsn = os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]
    with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as outsider:
        agent, credential = add_agent(owner, "external.update")
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Permit fixture", "effect": "ALLOW", "operation": "external.update",
        }]}), 201)
        with psycopg.connect(admin_dsn, row_factory=dict_row, autocommit=True) as db:
            with scoped_transaction(db, tenant):
                expired = datetime.now(timezone.utc) - timedelta(minutes=1)
                configure_subscription(db, tenant, "evaluation", "trial", expired)
            with client(url, credential["token"]) as workload:
                first, second = [
                    success(workload.post("/v1/actions/submit", json=action(agent, "external.update", key)))["id"]
                    for key in ("meter-first", "meter-second")
                ]
                assert owner.post("/v1/agents", json={"name": "Expired"}).status_code == 423
                assert workload.post(f"/v1/actions/{first}/dispatch").status_code == 423
                assert success(owner.get("/v1/billing"))["usage"]["dispatches"] == 0
                assert success(outsider.get("/v1/billing"))["subscription"] is None
                with scoped_transaction(db, tenant):
                    configure_subscription(db, tenant, "evaluation", "active", None)
                    db.execute(
                        """
                        INSERT INTO enterprise_dispatch_meter (tenant_id,month,dispatched)
                        VALUES (%s,date_trunc('month',clock_timestamp() AT TIME ZONE 'UTC')::date,999)
                        """,
                        (tenant,),
                    )
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(lambda job: workload.post(f"/v1/actions/{job}/dispatch").status_code, (first, second)))
                assert sorted(results) == [200, 429]
                plan = success(owner.get("/v1/billing"))
                assert plan["usage"] == {"dispatches": 1000, "registered_agents": 1}
                for i in range(9):
                    success(owner.post("/v1/agents", json={"name": f"Allowed {i}"}), 201)
                assert owner.post("/v1/agents", json={"name": "Over limit"}).status_code == 429
                assert success(owner.get("/v1/billing"))["usage"]["registered_agents"] == 10
