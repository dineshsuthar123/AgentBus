"""Exercise the actual process against two tenants on disposable PostgreSQL."""

import time
from contextlib import ExitStack

import pytest

from test_runtime import enterprise_runtime, worker_process  # noqa: F401
from test_workflows import definition, launch, run_status, step, wait_for_run


@pytest.mark.parametrize("pending", [False, True], ids=["idle", "contended"])
def test_ready_tenant_advances_while_first_organization_is_locked(enterprise_runtime, pending):
    client = enterprise_runtime.client
    alpha, first = enterprise_runtime.create_tenant()
    beta, second = enterprise_runtime.create_tenant()

    def enqueue(owner):
        assert definition(client, owner, [step("verify")]).status_code == 201
        response = launch(client, owner)
        assert response.status_code == 202
        return response.json()["id"]

    def verified(run):
        assert run["status"] == "succeeded"
        job, = run["steps"]
        assert job["result"]["match"] and job["fence"] == 1

    alpha_run = enqueue(first) if pending else None
    beta_run = enqueue(second)

    with ExitStack() as workers:
        with client.app.state.db.transaction(alpha) as conn:
            # Block the FOR UPDATE claim while allowing worker registration's FK check.
            assert conn.execute(
                "SELECT id FROM organizations WHERE id = %s FOR NO KEY UPDATE", (alpha,)
            ).fetchone()
            process = workers.enter_context(worker_process(enterprise_runtime.dsn, f"{alpha},{beta}"))
            deadline = time.monotonic() + 12
            while True:
                assert process.poll() is None
                during = run_status(client, second, beta_run)
                if during["status"] != "running" or time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
            if pending:
                assert run_status(client, first, alpha_run)["steps"][0]["status"] == "queued"

        if pending:
            verified(wait_for_run(client, first, alpha_run, lambda run: run["status"] == "succeeded"))
        verified(during)
