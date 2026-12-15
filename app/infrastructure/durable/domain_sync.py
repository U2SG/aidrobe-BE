"""Server-issued delivery Runs for trusted cross-database domain receipts."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.application.durable.control import TERMINAL, Refusal, fingerprint, new_id
from app.application.durable.runtime import RunRef
from app.infrastructure.durable.control import insert_run, require_home, start_run, thread_record
from app.infrastructure.durable.ledger import PendingEvent, append, set_tenant


async def ensure_sync_run(
    db: AsyncSession, tenant: UUID, thread: str, generation: UUID, epoch: int, domain_commit_id: UUID,
    *, receipt_id: str,
) -> str:
    """Call in the same platform transaction as ingest_receipt for this immutable receipt."""
    scope = await thread_record(db, tenant, thread, lock=True)
    require_home(scope["home_region"])
    if scope["thread_generation"] != generation:
        raise Refusal(409, "fenced", "Receipt belongs to an earlier Thread generation")
    args = {"tenant": tenant, "thread": thread, "commit": domain_commit_id, "receipt": receipt_id}
    # Even after cancellation, a lost acknowledgement must reach inbox dedup
    # without starting a replacement Run. ingest_receipt verifies the payload.
    seen = await db.scalar(text("""
        SELECT c.run_id FROM agent_domain_inbox i JOIN agent_domain_commits c USING (tenant_id,domain_commit_id)
        WHERE i.tenant_id=:tenant AND i.product_code='aidrobe' AND i.receipt_id=:receipt
          AND c.thread_id=:thread AND c.domain_commit_id=:commit
    """), args)
    if seen is not None:
        return str(seen)
    if scope["lease_epoch"] != epoch:
        raise Refusal(409, "fenced", "Receipt was issued under an earlier lease epoch")
    prior = (await db.execute(text("""
        SELECT s.thread_id,s.run_id,r.status,c.status AS commit_status FROM agent_domain_sync_runs s
        JOIN agent_runs r USING (tenant_id,thread_id,run_id)
        JOIN agent_domain_commits c USING (tenant_id,domain_commit_id)
        WHERE s.tenant_id=:tenant AND s.domain_commit_id=:commit
    """), args)).mappings().one_or_none()
    if prior is not None:
        if prior["thread_id"] != thread:
            raise Refusal(409, "commit_conflict", "Domain commit belongs to a different Thread")
        if (prior["status"] not in {"cancel_requested", "cancelled"}
                or prior["commit_status"] in {"confirmed", "failed"}):
            return str(prior["run_id"])
    run = new_id()
    run_input = {"runId": run, "threadId": thread, "messages": [], "protocolVersion": "1.0"}
    await insert_run(db, tenant, run_input, new_id(), fingerprint([str(domain_commit_id), run_input]), [])
    linked = await db.scalar(text("""
        INSERT INTO agent_domain_sync_runs(tenant_id,thread_id,domain_commit_id,run_id)
        VALUES (:tenant,:thread,:commit,:run)
        ON CONFLICT (tenant_id,domain_commit_id) DO UPDATE SET run_id=excluded.run_id
          WHERE agent_domain_sync_runs.thread_id=excluded.thread_id
        RETURNING run_id
    """), {**args, "run": run})
    if linked is None:
        raise Refusal(409, "commit_conflict", "Domain commit belongs to a different Thread")
    started = {"type": "RUN_STARTED", "threadId": thread, "runId": run, "protocolVersion": "1.0"}
    await start_run(db, tenant, thread, run, epoch, "domain_sync", [PendingEvent(run, started)])
    return run


async def advance_sync_run(factory: async_sessionmaker[AsyncSession], ref: RunRef) -> str:
    tenant = UUID(ref.tenant_id)
    history = activity.info().workflow_run_id if activity.in_activity() else None
    args = {"tenant": tenant, "thread": ref.thread_id, "run": ref.run_id, "workflow": ref.workflow_id,
            "epoch": ref.epoch, "history": history}
    async with factory.begin() as db:
        await set_tenant(db, tenant)
        scope = await db.scalar(text("""
            SELECT home_region FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread AND owner_id=:tenant
              AND status='active' AND lease_epoch=:epoch AND product_code='aidrobe' FOR UPDATE
        """), args)
        if scope is None:
            return "retired"
        require_home(scope)
        row = (await db.execute(text("""
            SELECT r.status,c.status AS commit_status,u.deactivated_at,u.purged_at
            FROM agent_runs r JOIN users u ON u.id=r.principal_id
            LEFT JOIN agent_domain_sync_runs s USING (tenant_id,thread_id,run_id)
            LEFT JOIN agent_domain_commits c ON (c.tenant_id,c.domain_commit_id)=(s.tenant_id,s.domain_commit_id)
            WHERE r.tenant_id=:tenant AND r.thread_id=:thread AND r.run_id=:run AND r.principal_id=:tenant
              AND r.workflow_id=:workflow FOR UPDATE OF r
        """), args)).mappings().one_or_none()
        if row is None:
            return "retired"
        if row["status"] in TERMINAL:
            return str(row["status"])
        stage = row["commit_status"]
        if row["status"] == "cancel_requested" or row["deactivated_at"] or row["purged_at"]:
            status, code = "cancelled", "cancelled"
        elif stage in {"pending_sync", "reconciling"}:
            await db.execute(text("""
                UPDATE agent_runs SET status='running',workflow_run_ref=coalesce(:history,workflow_run_ref),
                    updated_at=now() WHERE tenant_id=:tenant AND run_id=:run
                    AND (status='accepted' OR workflow_run_ref IS DISTINCT FROM coalesce(:history,workflow_run_ref))
            """), args)
            return "running"
        elif stage in {"confirmed", "failed"}:
            status, code = ("completed", "confirmed") if stage == "confirmed" else ("failed", "domain_commit_failed")
        else:
            # A missing authority is a data-plane fault. Temporal retries this
            # read; the client cannot infer a business result from elapsed time.
            raise RuntimeError("Missing authoritative domain commit")
        event: dict[str, Any]
        if status == "failed":
            event = {"type": "RUN_ERROR", "code": code, "message": "The domain service confirmed that saving failed."}
        else:
            event = {"type": "RUN_FINISHED", "runId": ref.run_id, "threadId": ref.thread_id,
                     "outcome": {"type": "success" if status == "completed" else "cancelled"}}
        seq = await append(db, tenant, ref.thread_id, PendingEvent(ref.run_id, event), expected_epoch=ref.epoch)
        await db.execute(text("""
            UPDATE agent_runs SET status=:status,outcome_code=:code,end_seq_id=:seq,
                workflow_run_ref=coalesce(:history,workflow_run_ref),updated_at=now(),finished_at=now()
            WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
        """), {**args, "status": status, "code": code, "seq": seq})
        return status
