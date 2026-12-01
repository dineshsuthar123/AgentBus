"""Deterministic workflow for the isolated Temporal comparison."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy


@workflow.defn
class CounterWorkflow:
    @workflow.run
    async def run(self, operation_id: str) -> int:
        return await workflow.execute_activity(
            "apply_counter",
            operation_id,
            result_type=int,
            start_to_close_timeout=timedelta(seconds=4),
            retry_policy=RetryPolicy(initial_interval=timedelta(milliseconds=100), maximum_attempts=2),
        )
