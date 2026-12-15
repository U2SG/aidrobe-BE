"""Deterministic Temporal definitions. Domain IO lives exclusively in Activities."""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError

from app.application.durable.dag import AIDROBE_DECISION, DagCall
from app.application.durable.runtime import RunRef
from app.infrastructure.durable.dag_workflow import execute_definition


@workflow.defn(name="durable.aidrobe.decision.v1")
class DecisionWorkflow:
    @workflow.run
    async def run(self, ref: RunRef) -> str:
        if workflow.patched("aidrobe-decision-dag-v1"):
            return await execute_definition(DagCall(ref, AIDROBE_DECISION.name), AIDROBE_DECISION)
        result: str = await workflow.execute_activity(
            "durable.decide.v1", ref, result_type=str,
            start_to_close_timeout=timedelta(minutes=4), heartbeat_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        return result


@workflow.defn(name="durable.run.v1")
class RunWorkflow:
    def __init__(self) -> None:
        self.cancel_requested = False
        self.stage = "accepted"
        self._decision: asyncio.Future[str] | None = None

    @workflow.signal
    def request_cancel(self) -> None:
        self.cancel_requested = True
        if self._decision is not None:
            self._decision.cancel()

    @workflow.query
    def current_stage(self) -> str:
        return self.stage

    @workflow.run
    async def run(self, ref: RunRef) -> str:
        self.stage = "preparing"
        result = "cancelled"
        try:
            if not self.cancel_requested:
                result = await workflow.execute_activity(
                    "durable.prepare.v1", ref, result_type=str, start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=5),
                )
            if result == "ready":
                self.stage = "deciding"
                cancellable = workflow.patched("cancel-active-decision-v1")
                if cancellable and self.cancel_requested:
                    result = "cancelled"
                else:
                    decision = await workflow.start_child_workflow(
                        DecisionWorkflow.run, ref, id=f"{ref.workflow_id}/decision",
                    )
                    if cancellable:
                        self._decision = decision
                        if self.cancel_requested:
                            decision.cancel()
                    try:
                        result = await decision
                    finally:
                        self._decision = None
            if result == "committed":
                self.stage = "narrating"
                result = await workflow.execute_activity(
                    "durable.narrate.v1", ref, result_type=str, start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(maximum_attempts=5),
                )
        except asyncio.CancelledError:
            if not self.cancel_requested:
                raise
            result = "cancelled"
        except (ActivityError, ChildWorkflowError):
            # The platform cancellation request is also persisted with its
            # command. Settlement reads it before deciding the public outcome.
            result = "execution_failed"
        self.stage = "settling"
        # Never abandon the terminal index after a transient PostgreSQL outage.
        # Payload contains references and outcome code, no input or provider response.
        self.stage = await workflow.execute_activity(
            "durable.settle.v1", args=[ref, result], result_type=str,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=2)),
        )
        return self.stage

