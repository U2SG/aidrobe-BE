"""Acquire a previously admitted product job by its complete lease, then use the product executor."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.config.settings import get_settings
from app.infrastructure.durable.tryon_workflow import TryOnClaimRef, TryOnJobWorkflow
from app.infrastructure.persistence.models.async_job import AsyncJob
from app.infrastructure.persistence.session import AsyncSessionLocal


async def _claimed_job(session: AsyncSession, ref: TryOnClaimRef) -> AsyncJob | None:
    result = await session.scalars(select(AsyncJob).where(
        AsyncJob.id == UUID(ref.job_id), AsyncJob.job_type == "tryon", AsyncJob.user_id == UUID(ref.owner_id),
        AsyncJob.target_id == UUID(ref.asset_id), AsyncJob.status == "running", AsyncJob.attempts == ref.attempt,
        AsyncJob.lease_expires_at == datetime.fromisoformat(ref.lease_until),
        AsyncJob.lease_expires_at > datetime.now(UTC),
    ).with_for_update())
    return result.one_or_none()


@activity.defn(name="durable.tryon.cancel.v1")
async def record_tryon_cancellation(ref: TryOnClaimRef) -> None:
    async with AsyncSessionLocal.begin() as session:
        job = await session.scalar(select(AsyncJob).where(
            AsyncJob.id == UUID(ref.job_id), AsyncJob.job_type == "tryon", AsyncJob.user_id == UUID(ref.owner_id),
            AsyncJob.target_id == UUID(ref.asset_id), AsyncJob.status.in_(("running", "queued")),
        ).with_for_update())
        if job is None:
            return
        payload = dict(job.payload or {})
        current = (job.status == "running" and job.attempts == ref.attempt
                   and job.lease_expires_at == datetime.fromisoformat(ref.lease_until))
        # Persisted dispatch receipts survive lease recovery. An explicit user revive starts a new grant.
        if current or ref.workflow_id in payload.get("tryon_dispatched_claims", []):
            job.payload = {**payload, "provider_cancel_requested": True}


@activity.defn(name="durable.tryon.execute.v1")
async def execute_tryon_job(ref: TryOnClaimRef) -> str:
    from app.infrastructure.workers.static_tryon_worker import _process_one, reconcile_static_tryon_reservations

    async with AsyncSessionLocal.begin() as session:
        job = await _claimed_job(session, ref)
    if job is None:
        return "stale_claim"

    async def heartbeat() -> None:
        while True:
            activity.heartbeat()
            await asyncio.sleep(5)

    async with asyncio.TaskGroup() as tasks:
        pulse = tasks.create_task(heartbeat())
        try:
            await _process_one(job)
        finally:
            pulse.cancel()
    await reconcile_static_tryon_reservations()
    async with AsyncSessionLocal() as session:
        status = await session.scalar(select(AsyncJob.status).where(AsyncJob.id == job.id))
    return status or "deleted"


async def dispatch_tryon_claim(address: str, job: AsyncJob) -> None:
    if job.user_id is None or job.target_id is None or job.lease_expires_at is None:
        from app.infrastructure.workers.static_tryon_worker import _process_one

        # Old malformed product jobs follow their existing invalid_payload / dead-letter path.
        await _process_one(job)
        return
    ref = TryOnClaimRef(
        str(job.id), str(job.user_id), str(job.target_id), job.attempts, job.lease_expires_at.isoformat(),
    )
    async with AsyncSessionLocal.begin() as session:
        current = await _claimed_job(session, ref)
        if current is None:
            return
        payload = dict(current.payload or {})
        issued = payload.get("tryon_dispatched_claims", [])
        if ref.workflow_id not in issued:
            current.payload = {**payload, "tryon_dispatched_claims": [*issued, ref.workflow_id]}
    region = get_settings().DURABLE_REGION
    default_queue = "aidrobe-durable" if region == "local" else f"aidrobe-durable-{region}"
    async with asyncio.timeout(12):
        client = await Client.connect(address, namespace=os.environ.get("TEMPORAL_NAMESPACE", "default"))
        try:
            await client.start_workflow(
                TryOnJobWorkflow.run, ref, id=ref.workflow_id,
                task_queue=os.environ.get("TEMPORAL_TASK_QUEUE", default_queue),
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE, rpc_timeout=timedelta(seconds=5),
            )
        except WorkflowAlreadyStartedError:
            pass
