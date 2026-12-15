"""Bridge committed job transitions. Observation never invokes or repeats a provider."""
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.application.durable.control import Refusal
from app.application.durable.runtime import TERMINAL, RunRef
from app.infrastructure.durable.ledger import PendingEvent, append_batch, set_tenant
from app.infrastructure.durable.region import require_home

QUERIES = {
    "import": "SELECT task_status FROM import_tasks WHERE user_id=:owner AND id=:resource FOR SHARE",
    "tryon": """SELECT generation_status FROM outfit_visual_assets WHERE user_id=:owner AND id=:resource
                AND visual_type='static_tryon' FOR SHARE""",
}
_SUCCESS = {"waiting_confirm", "completed", "ready"}
_FAILURE = {"failed", "rejected_by_quality_gate", "resource_deleted"}


def stage_event(run: str, kind: str, resource: str, stage: str) -> PendingEvent:
    return PendingEvent(run, {
        "type": "ACTIVITY_SNAPSHOT", "messageId": f"{run}/resource",
        "activityType": f"aidrobe.{kind}", "content": {"resource_id": resource, "stage": stage},
    })


async def attach_watch(db: AsyncSession, owner: UUID, thread: str, run: str, watch: dict[str, Any]) -> str:
    try:
        resource = UUID(watch["resource_id"])
    except ValueError as exc:
        raise Refusal(422, "invalid_resource", "Expected a domain resource UUID") from exc
    kind = watch["kind"]
    # SHARE ensures the initial read and subscription cannot straddle a domain update.
    stage = await db.scalar(text(QUERIES[kind]), {"owner": owner, "resource": resource})
    if stage is None:
        raise Refusal(404, "resource_unavailable", "Resource unavailable")
    args = {"owner": owner, "thread": thread, "run": run, "kind": kind, "resource": resource, "stage": stage}
    await db.execute(text("""
        INSERT INTO agent_resource_watches(tenant_id,thread_id,run_id,kind,resource_id,initial_stage)
        VALUES (:owner,:thread,:run,:kind,:resource,:stage)
    """), args)
    return str(stage)


class ObservationActivities:
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self.factory = factory

    @activity.defn(name="durable.deliver-stages.v1")
    async def deliver(self, ref: RunRef) -> str:
        if ref.mode == "domain_sync":
            from app.infrastructure.durable.domain_sync import advance_sync_run

            return await advance_sync_run(self.factory, ref)
        owner = UUID(ref.tenant_id)
        args = {"tenant": owner, "thread": ref.thread_id, "run": ref.run_id, "workflow": ref.workflow_id}
        async with self.factory.begin() as db:
            await set_tenant(db, owner)
            await db.execute(text("""
                SELECT thread_id FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread FOR UPDATE
            """), args)
            run = (await db.execute(text("""
                SELECT r.status,t.lease_epoch,t.home_region,t.status AS thread_status,u.deactivated_at
                FROM agent_runs r JOIN agent_threads t USING (tenant_id,thread_id)
                JOIN users u ON u.id=t.owner_id AND u.id=r.principal_id
                WHERE r.tenant_id=:tenant AND r.thread_id=:thread AND r.run_id=:run
                  AND r.workflow_id=:workflow FOR UPDATE OF r
            """), args)).mappings().one_or_none()
            if run is None or run["thread_status"] != "active" or ref.epoch != run["lease_epoch"]:
                return "retired"
            require_home(run["home_region"])
            if run["status"] in TERMINAL:
                return str(run["status"])
            watch = (await db.execute(text("""
                SELECT kind,resource_id,initial_stage FROM agent_resource_watches
                WHERE tenant_id=:tenant AND run_id=:run
            """), args)).mappings().one()
            pending = (await db.execute(text("""
                SELECT transition_id,stage FROM agent_resource_transitions WHERE tenant_id=:tenant AND run_id=:run
                ORDER BY transition_id LIMIT 33
            """), args)).mappings().all()
            events: list[PendingEvent] = []
            result = "running"
            last = 0
            if run["status"] == "cancel_requested" or run["deactivated_at"] is not None:
                result = "cancelled"
            elif watch["initial_stage"] in _SUCCESS | _FAILURE:
                result = "completed" if watch["initial_stage"] in _SUCCESS else "failed"
            else:
                for transition in pending[:32]:
                    last, stage = transition["transition_id"], transition["stage"]
                    events.append(stage_event(ref.run_id, watch["kind"], str(watch["resource_id"]), stage))
                    if stage in _SUCCESS or stage in _FAILURE:
                        result = "completed" if stage in _SUCCESS else "failed"
                        break
            if result != "running":
                terminal: dict[str, Any] = (
                    {"type": "RUN_ERROR", "code": "resource_failed", "message": "Resource processing ended."}
                    if result == "failed" else {
                        "type": "RUN_FINISHED", "threadId": ref.thread_id, "runId": ref.run_id,
                        "outcome": {"type": "cancelled" if result == "cancelled" else "success"},
                    }
                )
                events.append(PendingEvent(ref.run_id, terminal))
            seqs = await append_batch(db, owner, ref.thread_id, events, expected_epoch=ref.epoch) if events else []
            if result != "running":
                await db.execute(text("""
                    UPDATE agent_runs SET status=:result,outcome_code=:result,finished_at=now(),updated_at=now(),
                    end_seq_id=:end WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
                """), {**args, "result": result, "end": seqs[-1]})
                await db.execute(text("DELETE FROM agent_resource_watches WHERE tenant_id=:tenant AND run_id=:run"),
                                 args)
            else:
                await db.execute(text("""
                    DELETE FROM agent_resource_transitions
                    WHERE tenant_id=:tenant AND run_id=:run AND transition_id<=:last
                """), {**args, "last": last})
                if run["status"] != "running":
                    await db.execute(text("""
                        UPDATE agent_runs SET status='running',updated_at=now() WHERE tenant_id=:tenant AND run_id=:run
                    """), args)
            return "more" if result == "running" and len(pending) > 32 else result
