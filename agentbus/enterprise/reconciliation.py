from __future__ import annotations

from datetime import datetime, timezone

from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .audit import digest_json
from .models import CounterInput, Outcome

trace_context = TraceContextTextMapPropagator()


def record_dispatch(conn, row: dict, channel: str) -> None:
    carrier: dict[str, str] = {}
    trace_context.inject(carrier)
    conn.execute(
        """
        INSERT INTO action_reconciliation_outbox (tenant_id,action_id,channel,available_at,traceparent)
        VALUES (%s,%s,%s,clock_timestamp() + make_interval(secs => %s),%s)
        """,
        (row["tenant_id"], row["id"], channel, 3 if channel == "counter" else 600, carrier.get("traceparent")),
    )


def complete_dispatch(conn, action_id: str) -> None:
    conn.execute(
        """
        UPDATE action_reconciliation_outbox SET processed_at = clock_timestamp()
        WHERE action_id = %s AND processed_at IS NULL
        """,
        (action_id,),
    )


def due_action(conn) -> dict | None:
    return conn.execute(
        """
        SELECT action_id,channel,traceparent FROM action_reconciliation_outbox
        WHERE processed_at IS NULL AND available_at <= clock_timestamp()
        ORDER BY available_at, action_id LIMIT 1
        """
    ).fetchone()


def counter_evidence(
    conn, action_id: str, resource: str, form: CounterInput, *, applied: bool | None,
) -> tuple[Outcome, dict]:
    snapshot = conn.execute(
        "SELECT value,revision,last_action_id FROM verification_counters WHERE resource = %s", (resource,),
    ).fetchone()
    historical = conn.execute(
        "SELECT revision,value FROM verification_counter_history WHERE action_id = %s AND resource = %s",
        (action_id, resource),
    ).fetchone()
    matched = historical is not None and (
        historical["revision"], historical["value"]
    ) == (form.expected_revision + 1, form.value)
    current_match = snapshot is not None and snapshot["last_action_id"] == action_id and (
        snapshot["revision"], snapshot["value"]
    ) == (form.expected_revision + 1, form.value)
    if matched or current_match:
        outcome: Outcome = "VERIFIED_SUCCESS"
    elif applied is False or (snapshot is not None and snapshot["revision"] > form.expected_revision):
        outcome = "CONFLICT"
    else:
        outcome = "UNCERTAIN"
    return outcome, {
        "version": 2, "source": "postgres.counter.read", "matched": matched or current_match,
        "revision": historical["revision"] if matched else (snapshot["revision"] if snapshot else 0),
        "action_marker_matches": matched or current_match, "current_state_matches": current_match,
        "observed_state_digest": digest_json(historical if matched else snapshot),
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }
