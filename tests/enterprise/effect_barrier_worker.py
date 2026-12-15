"""Disposable child worker. Parent independently checks the target before releasing the barrier."""

import json
import os
import sys
from pathlib import Path

from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.db import Database
from agentbus.enterprise.effects import load_effect_connectors, start_dispatch
from agentbus.enterprise.runtime.store import RuntimeStore


def main():
    db = Database(os.environ["SYNDRA_ENTERPRISE_DSN"])
    db.open()
    try:
        store = RuntimeStore(db)
        tenant = os.environ["SYNDRA_TEST_WORKFLOW_TENANT"]
        claim = store.claim(tenant, "isolated-worker", 6, pool="verified-effects")
        assert claim is not None

        class InterceptObservation(ActionService):
            def _observe_prepared_effect(self, probe, **_):
                # The fixture deliberately closes the socket after its durable
                # commit. Never let this process observe or settle that write.
                marker = Path(os.environ["SYNDRA_TEST_BARRIER"])
                pending = marker.with_suffix(".pending")
                pending.write_text(json.dumps({
                    "operation_id": probe.operation_id, "action_id": probe.action_id,
                    "fence": probe.verification_fence, "job_id": claim.job_id,
                }), encoding="ascii")
                pending.replace(marker)
                if sys.stdin.buffer.read(1) != b"R":
                    raise RuntimeError("Barrier was not released")
                # Exercise both the workflow guard and the outbox's own
                # single-dispatch fence after another worker has recovered.
                with db.transaction(tenant) as conn:
                    assert not store.permits_verified_dispatch(conn, claim)
                    assert start_dispatch(conn, probe) is None
                assert not store.heartbeat(claim, 6)
                assert not store.finish_verified_job(claim)
                assert not store.finish(claim, {"replayed": True}, observed=True)
                return {}

        catalog = load_effect_connectors(os.environ["SYNDRA_ENTERPRISE_EFFECT_CONNECTORS"], preview=True)
        actions = InterceptObservation(db, effect_connectors=catalog)
        probe, principal = store.prepare_verified_job(claim, actions)
        actions.execute_prepared_effect(
            probe, principal, workflow_guard=lambda conn: store.permits_verified_dispatch(conn, claim),
        )
    finally:
        db.close()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Recovery acceptance requires assertions enabled")
    main()
