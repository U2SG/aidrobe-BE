"""Compare-and-swap of a quiescent Thread on one authoritative PostgreSQL primary."""
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.control import Refusal
from app.config.settings import get_settings
from app.infrastructure.durable.ledger import set_tenant


def require_home(region: str) -> None:
    if region != get_settings().DURABLE_REGION:
        raise Refusal(421, "wrong_home_region", "Route this command to the Thread home region", home_region=region)


async def transfer_quiescent_thread(
    session: AsyncSession, tenant: UUID, thread: str, *, source: str, target: str, expected_epoch: int,
    expected_generation: UUID,
) -> int:
    """Operator port. Federated storage promotion/consensus is outside this transaction."""
    if source == target or not 1 <= len(target) <= 32:
        raise ValueError("invalid target region")
    await set_tenant(session, tenant)
    args = {"tenant": tenant, "thread": thread, "source": source, "target": target, "epoch": expected_epoch}
    current = (await session.execute(text("""
        SELECT home_region,lease_epoch,thread_generation FROM agent_threads
        WHERE tenant_id=:tenant AND thread_id=:thread AND status='active' FOR UPDATE
    """), args)).mappings().one_or_none()
    if current is None or current["thread_generation"] != expected_generation:
        raise Refusal(409, "fenced", "Thread incarnation has changed")
    if current["lease_epoch"] == expected_epoch + 1 and current["home_region"] == target:
        return int(current["lease_epoch"])
    if current["lease_epoch"] != expected_epoch or current["home_region"] != source:
        raise Refusal(409, "fenced", "Thread ownership has changed")
    busy = await session.scalar(text("""
        SELECT EXISTS(SELECT 1 FROM agent_runs WHERE tenant_id=:tenant AND thread_id=:thread
                      AND status IN ('accepted','running','cancel_requested'))
    """), args)
    if busy:
        raise Refusal(409, "active_workflows", "Active workflows require coordinated failover")
    new_epoch = await session.scalar(text("""
        UPDATE agent_threads SET lease_epoch=lease_epoch+1,home_region=:target,updated_at=now()
        WHERE tenant_id=:tenant AND thread_id=:thread RETURNING lease_epoch
    """), args)
    return int(new_epoch)
