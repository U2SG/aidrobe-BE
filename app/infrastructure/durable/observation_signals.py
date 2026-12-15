"""Wake observation workflows from the persisted transition journal."""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client

from app.config.settings import get_settings
from app.infrastructure.durable.ledger import set_tenant
from app.infrastructure.durable.observation_workflow import ObservationWorkflow

logger = logging.getLogger(__name__)


async def signal_observers(factory: async_sessionmaker[AsyncSession], client: Client) -> None:
    while True:
        try:
            async with factory() as db:
                watches = (await db.execute(text("""
                    SELECT w.tenant_id,w.run_id,r.workflow_id,max(e.transition_id) AS latest
                    FROM agent_resource_watches w JOIN agent_resource_transitions e USING(tenant_id,run_id)
                    JOIN agent_runs r USING(tenant_id,run_id)
                    JOIN agent_threads t ON t.tenant_id=r.tenant_id AND t.thread_id=r.thread_id
                    WHERE r.status='running' AND e.transition_id>w.notified_through AND w.notify_after<=now()
                      AND t.status='active' AND t.home_region=:region
                    GROUP BY w.tenant_id,w.run_id,r.workflow_id ORDER BY min(e.transition_id) LIMIT 32
                """), {"region": get_settings().DURABLE_REGION})).mappings().all()
            for watch in watches:
                ok = True
                try:
                    handle = client.get_workflow_handle(watch["workflow_id"])
                    await handle.signal(ObservationWorkflow.stage_committed, rpc_timeout=timedelta(seconds=2))
                except Exception as exc:
                    ok = False
                    logger.warning("durable observer signal unavailable error=%s", type(exc).__name__)
                async with factory.begin() as db:
                    await set_tenant(db, watch["tenant_id"])
                    await db.execute(text("""
                        UPDATE agent_resource_watches w
                        SET notified_through=CASE WHEN :ok THEN greatest(notified_through,:latest)
                            ELSE notified_through END,
                        notify_after=CASE WHEN :ok THEN now() ELSE now()+interval '1 second' END
                        WHERE tenant_id=:tenant_id AND run_id=:run_id
                            AND EXISTS (SELECT 1 FROM agent_runs r WHERE r.tenant_id=w.tenant_id
                                AND r.run_id=w.run_id AND r.workflow_id=:workflow_id)
                    """), {**watch, "ok": ok})
        except Exception as exc:
            logger.warning("durable observer journal unavailable error=%s", type(exc).__name__)
            await asyncio.sleep(1)
        await asyncio.sleep(0.05)
