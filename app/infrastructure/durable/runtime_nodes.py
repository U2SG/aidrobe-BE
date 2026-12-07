"""State transitions for the single Aidrobe Ask decision node."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.plugin import DomainRejected
from app.application.durable.runtime import RunRef

# A suspended decision belongs to its original, terminal interrupt Run.
# A resume creates a new Run and a new node.
_SUCCESSORS = {
    "scheduled": {"running", "retry_wait", "failed", "cancel_requested"},
    "retry_wait": {"running", "failed", "cancel_requested"},
    "running": {"completed", "waiting_external", "failed", "manual_review", "cancel_requested"},
    "cancel_requested": {"cancelled"},
}


@dataclass(frozen=True)
class AskNode:
    id: UUID
    status: str
    fence: int


async def read_ask_node(session: AsyncSession, ref: RunRef) -> AskNode | None:
    row = (await session.execute(text("""
        SELECT n.node_execution_id,n.status,n.fencing_token FROM agent_run_nodes n
        JOIN agent_runs r USING (tenant_id,run_id)
        JOIN agent_threads t ON (r.tenant_id,r.thread_id)=(t.tenant_id,t.thread_id)
        WHERE n.tenant_id=:tenant AND n.run_id=:run AND n.node_key='ask'
          AND r.thread_id=:thread AND r.workflow_id=:workflow AND t.lease_epoch=:epoch
    """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id, "thread": ref.thread_id,
           "workflow": ref.workflow_id, "epoch": ref.epoch})).one_or_none()
    return None if row is None else AskNode(row.node_execution_id, row.status, row.fencing_token)


async def transition_ask_node(
    session: AsyncSession, ref: RunRef, node: AskNode, target: str, *,
    error: str | None = None, output_ref: str | None = None, attempt: int | None = None,
) -> AskNode:
    """Caller holds the authorized Thread/Run locks; an executing Activity keeps its claim across transactions."""
    if target not in _SUCCESSORS.get(node.status, set()) or (target == "running") != (attempt is not None):
        raise DomainRejected("node_transition_conflict")
    if attempt is not None and attempt < 1:
        raise DomainRejected("node_transition_conflict")
    if (target == "completed") != bool(output_ref):
        raise DomainRejected("node_transition_conflict")
    row = (await session.execute(text("""
        UPDATE agent_run_nodes SET status=:target,
            attempt=coalesce(CAST(:attempt AS integer),attempt),
            fencing_token=fencing_token + CASE WHEN :claim THEN 1 ELSE 0 END,
            started_at=CASE WHEN :claim THEN coalesce(started_at,now()) ELSE started_at END,
            completed_at=CASE WHEN :terminal THEN now() ELSE completed_at END,
            last_error=:error,output_ref=coalesce(:output,output_ref)
        WHERE tenant_id=:tenant AND run_id=:run AND node_key='ask' AND node_execution_id=:node
          AND status=:previous AND fencing_token=:fence
          AND (NOT :claim OR CAST(:attempt AS integer)>attempt)
          AND EXISTS (SELECT 1 FROM agent_runs r JOIN agent_threads t USING (tenant_id,thread_id)
                      WHERE r.tenant_id=:tenant AND r.run_id=:run AND r.thread_id=:thread
                        AND r.workflow_id=:workflow AND t.status='active' AND t.lease_epoch=:epoch)
        RETURNING fencing_token
    """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id, "node": node.id, "previous": node.status,
           "thread": ref.thread_id, "workflow": ref.workflow_id, "epoch": ref.epoch,
           "fence": node.fence, "target": target, "claim": target == "running", "attempt": attempt,
           "terminal": target in {"completed", "failed", "cancelled", "manual_review"},
           "error": error, "output": output_ref})).scalar_one_or_none()
    if row is None:
        raise DomainRejected("node_transition_conflict")
    return AskNode(node.id, target, row)
