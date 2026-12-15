"""Temporal composition of registered Activities and nested Workflow executions."""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError

from app.application.durable.dag import (
    DagCall,
    DagDefinition,
    DagNode,
    NodeCall,
    run_dag,
)


@workflow.defn(name="durable.registered-dag.v1")
class RegisteredDagWorkflow:
    def __init__(self) -> None:
        self.requested_cancel = False
        self.execution: asyncio.Task[str] | None = None

    @workflow.signal
    def request_cancel(self) -> None:
        self.requested_cancel = True
        if self.execution is not None and not self.execution.done() and not self.execution.cancelling():
            self.execution.cancel()

    @workflow.run
    async def run(self, graph: DagCall) -> str:
        if workflow.info().workflow_id != graph.workflow_id:
            raise ApplicationError("dag_workflow_identity_mismatch", non_retryable=True)
        definition: DagDefinition = await workflow.execute_activity(
            "durable.dag.resolve.v1", graph, result_type=DagDefinition,
            start_to_close_timeout=timedelta(seconds=30), retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if self.requested_cancel:
            raise asyncio.CancelledError
        self.execution = asyncio.create_task(execute_definition(graph, definition))
        return await self.execution


async def execute_definition(graph: DagCall, definition: DagDefinition) -> str:
    async def execute(node: DagNode, inputs: dict[str, str]) -> str:
        if node.kind == "aidrobe_decision":
            outcome: str = await workflow.execute_activity(
                "durable.decide.v1", graph.run, result_type=str,
                start_to_close_timeout=timedelta(seconds=node.timeout_seconds), heartbeat_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=node.activity_attempts),
            )
            return outcome
        call = NodeCall(graph, node, inputs)
        timeout = timedelta(seconds=node.timeout_seconds)
        retry = RetryPolicy(maximum_attempts=node.activity_attempts)
        try:
            if node.kind == "child":
                prior: str = await workflow.execute_activity(
                    "durable.dag.open-child.v1", call, result_type=str,
                    start_to_close_timeout=timedelta(seconds=30), retry_policy=retry,
                )
                if prior:
                    return prior
                invocation = DagCall(graph.run, node.target, str(call.execution_id), inputs)
                # Each child owns one invocation lifecycle. Its individual Activities retry;
                # Temporal replays its history after worker loss. A terminal child stays closed.
                child = workflow.execute_child_workflow(
                    RegisteredDagWorkflow.run, invocation, id=invocation.workflow_id,
                    cancellation_type=workflow.ChildWorkflowCancellationType.WAIT_CANCELLATION_COMPLETED,
                )
                # A workflow timer lets the child finish cancellation cleanup before closing its parent.
                output = await asyncio.wait_for(child, timeout=node.timeout_seconds)
                final: str = await workflow.execute_activity(
                    "durable.dag.finish.v1", args=[call, output], result_type=str,
                    start_to_close_timeout=timedelta(seconds=30), retry_policy=retry,
                )
                return final
            result: str = await workflow.execute_activity(
                "durable.dag.execute.v1", call, result_type=str, start_to_close_timeout=timeout,
                heartbeat_timeout=min(timeout, timedelta(seconds=30)), retry_policy=retry,
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            )
            return result
        except (ActivityError, ChildWorkflowError, asyncio.CancelledError, TimeoutError) as exc:
            code = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            await workflow.execute_activity(
                "durable.dag.fail.v1", args=[call, code], start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=2)),
            )
            if isinstance(exc, TimeoutError):
                raise ApplicationError("subagent_timeout", non_retryable=True) from exc
            raise

    return await run_dag(definition, execute, graph.inputs)
