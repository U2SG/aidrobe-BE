"""Run the Durable Temporal Worker and workflow command dispatcher."""

import asyncio
import os

from temporalio.client import Client
from temporalio.worker import Worker

from app.config.settings import get_settings
from app.infrastructure.durable.dag_activities import DagActivities
from app.infrastructure.durable.dag_workflow import RegisteredDagWorkflow
from app.infrastructure.durable.database import AskDatabaseLanes, ask_database_lanes
from app.infrastructure.durable.observation_signals import signal_observers
from app.infrastructure.durable.observation_workflow import ObservationWorkflow
from app.infrastructure.durable.observations import ObservationActivities
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.durable.runtime_commands import TemporalEngine, dispatch_loop
from app.infrastructure.durable.tryon_activity import execute_tryon_job, record_tryon_cancellation
from app.infrastructure.durable.tryon_workflow import TryOnJobWorkflow
from app.infrastructure.durable.workflow import DecisionWorkflow, RunWorkflow
from app.infrastructure.persistence.session import AsyncSessionLocal


async def main() -> None:
    client = await Client.connect(
        os.environ.get("TEMPORAL_ADDRESS", "localhost:7233"),
        namespace=os.environ.get("TEMPORAL_NAMESPACE", "default"),
    )
    region = get_settings().DURABLE_REGION
    default_queue = "aidrobe-durable" if region == "local" else f"aidrobe-durable-{region}"
    queue = os.environ.get("TEMPORAL_TASK_QUEUE", default_queue)
    async with ask_database_lanes(get_settings()) as lanes:
        await run_worker(client, queue, lanes)


async def run_worker(client: Client, queue: str, lanes: AskDatabaseLanes) -> None:
    activities = RuntimeActivities(
        AsyncSessionLocal,
        decision_factory=lanes.decision,
        evidence_factory=lanes.evidence,
        decision_concurrency=get_settings().DURABLE_ASK_DECISION_CONNECTIONS,
    )
    dag = DagActivities(AsyncSessionLocal)
    worker = Worker(
        client, task_queue=queue,
        workflows=[RunWorkflow, DecisionWorkflow, ObservationWorkflow, RegisteredDagWorkflow, TryOnJobWorkflow],
        activities=[
            ObservationActivities(AsyncSessionLocal).deliver, activities.prepare,
            activities.decide, activities.narrate, activities.settle,
            dag.resolve, dag.open_child, dag.finish, dag.execute, dag.fail,
            execute_tryon_job, record_tryon_cancellation,
        ],
    )
    async with worker, asyncio.TaskGroup() as dispatchers:
        dispatchers.create_task(dispatch_loop(AsyncSessionLocal, TemporalEngine(client, queue)))
        dispatchers.create_task(signal_observers(AsyncSessionLocal, client))


if __name__ == "__main__":
    asyncio.run(main())

