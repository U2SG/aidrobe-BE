"""Account lifecycle for platform tables managed by Alembic outside ORM metadata."""
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.durable.archive_erasures import tenant_held
from app.infrastructure.durable.ledger import set_tenant


async def erase_durable_data(db: AsyncSession, user_id: UUID) -> None:
    # This service also runs against pre-platform schemas during rolling upgrades.
    if not await db.scalar(text("SELECT to_regclass('agent_threads') IS NOT NULL")):
        return
    # An admitting transaction holds the account row FOR SHARE. A creation
    # that wins this lock is included in the subsequent Thread scan.
    await db.execute(text("SELECT id FROM users WHERE id=:user FOR UPDATE"), {"user": user_id})
    args = {"user": user_id}
    await set_tenant(db, user_id)
    if not await db.scalar(text("""
        SELECT EXISTS(SELECT 1 FROM agent_threads WHERE tenant_id=:user AND owner_id=:user)
    """), args):
        return
    held = await tenant_held(db, user_id)
    # Sealing fences workers, prevents replay and preserves evidence under hold.
    await db.execute(text("""
        UPDATE agent_threads SET status='sealed',lease_epoch=lease_epoch+1
        WHERE tenant_id=:user AND owner_id=:user AND status='active'
    """), args)
    if held:
        return
    if not await db.scalar(text("SELECT to_regclass('agent_archive_erasures') IS NOT NULL")):
        # During the 0062/0063 rollout there may already be immutable
        # archives. Keep their sealed manifest until a deletion can be queued.
        await db.execute(text("""
            DELETE FROM agent_threads t WHERE tenant_id=:user AND owner_id=:user AND NOT legal_hold
              AND NOT EXISTS (SELECT 1 FROM agent_archive_manifests m
                    WHERE (m.tenant_id,m.thread_id)=(t.tenant_id,t.thread_id))
        """), args)
        return
    await db.execute(text("""
        INSERT INTO agent_archive_erasures (tenant_id,object_key,object_version)
        SELECT m.tenant_id,m.object_key,m.object_version FROM agent_archive_manifests m
        JOIN agent_threads t USING (tenant_id,thread_id)
        WHERE t.tenant_id=:user AND t.owner_id=:user AND NOT t.legal_hold ON CONFLICT DO NOTHING
    """), args)
    await db.execute(text("""
        DELETE FROM agent_threads WHERE tenant_id=:user AND owner_id=:user AND NOT legal_hold
    """), args)
