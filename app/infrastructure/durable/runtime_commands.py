"""Claim SQL commands, call Temporal outside the transaction, CAS acknowledgement."""

import asyncio
import logging
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.application.durable.runtime import RunRef, WorkflowEnginePort
from app.config.settings import get_settings
from app.infrastructure.durable.ledger import set_tenant
from app.infrastructure.durable.observation_workflow import ObservationWorkflow
from app.infrastructure.durable.workflow import RunWorkflow

logger = logging.getLogger(__name__)


class TemporalEngine:
    def __init__(self, client: Client, task_queue: str) -> None:
        self.client = client
        self.task_queue = task_queue

    async def start(self, ref: RunRef) -> None:
        try:
            await self.client.start_workflow(
                ObservationWorkflow.run if ref.mode in {"observe", "domain_sync"} else RunWorkflow.run,
                ref, id=ref.workflow_id, task_queue=self.task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE, rpc_timeout=timedelta(seconds=10),
            )
        except WorkflowAlreadyStartedError:
            # Stable ID and REJECT_DUPLICATE cover a lost RPC acknowledgement even
            # when the workflow finished before the dispatcher recovered.
            return

    async def cancel(self, workflow_id: str) -> None:
        handle = self.client.get_workflow_handle(workflow_id)
        await handle.signal(RunWorkflow.request_cancel, rpc_timeout=timedelta(seconds=10))


async def dispatch_command(
    factory: async_sessionmaker[AsyncSession], engine: WorkflowEnginePort, *, tenant: UUID | None = None,
) -> bool:
    owner = uuid4().hex
    async with factory.begin() as session:
        if tenant is not None:
            await set_tenant(session, tenant)
        row = (await session.execute(text("""
            WITH candidate AS (
                SELECT c.command_id FROM agent_command_outbox c
                JOIN agent_threads t ON t.tenant_id=c.tenant_id AND t.thread_id=c.thread_id
                WHERE ((c.status IN ('pending','retry') AND c.next_attempt_at<=now())
                    OR (c.status='processing' AND c.locked_until<now()))
                  AND (CAST(:tenant AS uuid) IS NULL OR c.tenant_id=:tenant)
                  AND t.status='active' AND t.home_region=:region
                  AND (c.command_type='start' OR EXISTS (
                    SELECT 1 FROM agent_command_outbox s WHERE s.tenant_id=c.tenant_id
                      AND s.run_id=c.run_id AND s.command_type='start' AND s.status='dispatched'))
                ORDER BY c.next_attempt_at,c.created_at,c.command_id LIMIT 1 FOR UPDATE OF c SKIP LOCKED
            )
            UPDATE agent_command_outbox c SET status='processing',locked_by=:owner,
                locked_until=now()+interval '30 seconds',attempts=attempts+1,fencing_token=fencing_token+1
            FROM candidate WHERE c.command_id=candidate.command_id
            RETURNING c.command_id,c.tenant_id,c.thread_id,c.run_id,c.command_type,c.fencing_token,c.payload
        """), {"owner": owner, "tenant": tenant, "region": get_settings().DURABLE_REGION})).mappings().one_or_none()
        if row is None:
            return False
        run = (await session.execute(text("""
            SELECT r.workflow_id,r.status FROM agent_runs r
            WHERE r.tenant_id=:tenant_id AND r.run_id=:run_id AND r.thread_id=:thread_id
        """), dict(row))).mappings().one()
        ref = RunRef(
            str(row["tenant_id"]), row["thread_id"], row["run_id"], run["workflow_id"],
            int(row["payload"].get("epoch", 0)), str(row["payload"].get("mode", "ask")),
        )
    error: str | None = None
    try:
        if row["command_type"] == "start":
            await engine.start(ref)
        elif run["status"] == "cancel_requested":
            await engine.cancel(ref.workflow_id)
    except Exception as exc:
        error = type(exc).__name__
        logger.warning("Temporal command failed command_id=%s error=%s", row["command_id"], error)
    async with factory.begin() as session:
        await set_tenant(session, row["tenant_id"])
        await session.execute(text("""
            UPDATE agent_command_outbox SET status=CASE WHEN CAST(:error AS text) IS NULL THEN 'dispatched'
                    ELSE 'retry' END, last_error=:error,
                dispatched_at=CASE WHEN CAST(:error AS text) IS NULL THEN now() ELSE NULL END,
                next_attempt_at=now()+make_interval(secs=>least(300,attempts*attempts)),
                locked_by=NULL,locked_until=NULL
            WHERE tenant_id=:tenant_id AND command_id=:command_id AND locked_by=:owner AND fencing_token=:token
              AND locked_until>clock_timestamp()
        """), {"tenant_id": row["tenant_id"], "command_id": row["command_id"], "owner": owner,
               "token": row["fencing_token"], "error": error})
    return True


async def dispatch_loop(factory: async_sessionmaker[AsyncSession], engine: WorkflowEnginePort) -> None:
    while True:
        try:
            if await dispatch_command(factory, engine):
                continue
        except Exception as exc:
            logger.error("Temporal command dispatcher unavailable error=%s", type(exc).__name__)
        await asyncio.sleep(0.25)

