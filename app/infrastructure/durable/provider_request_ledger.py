"""Independent, tenant-scoped journal for external LLM request attempts."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.durable.runtime import RunRef
from app.application.ports.llm_context import ProviderRequestRecorder
from app.infrastructure.durable.ledger import set_tenant


class DurableProviderRequestRecorder(ProviderRequestRecorder):
    """Commit provider request evidence independently of the domain transaction.

    The Ask transaction can roll back after a successful provider response.
    This journal therefore writes through its own short transaction and stores
    only opaque IDs, model metadata, status and usage—not prompts or outputs.
    """

    def __init__(self, factory: async_sessionmaker[AsyncSession], ref: RunRef, execution_id: UUID) -> None:
        self.factory = factory
        self.tenant_id = UUID(ref.tenant_id)
        self.run_id = ref.run_id
        self.execution_id = execution_id

    async def started(
        self, request_attempt_id: UUID, *, provider: str, model: str, operation: str,
        client_request_id: str | None,
    ) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            await session.execute(text("""
                INSERT INTO agent_provider_requests (
                    tenant_id,request_attempt_id,run_id,tool_execution_id,provider,model,operation,
                    status,client_request_id
                ) VALUES (
                    :tenant,:attempt,:run,:execution,:provider,:model,:operation,'dispatching',:client_request
                )
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id, "run": self.run_id,
                "execution": self.execution_id, "provider": provider, "model": model,
                "operation": operation, "client_request": client_request_id,
            })

    async def response_received(
        self, request_attempt_id: UUID, *, provider_request_id: str | None, response_id: str | None,
        response_model: str | None = None, stored: bool, http_status: int, tokens_used: int,
    ) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            updated = await session.scalar(text("""
                UPDATE agent_provider_requests SET status='response_received',
                    provider_request_id=:provider_request,response_id=:response,response_model=:response_model,
                    stored=:stored,http_status=:http_status,tokens_used=:tokens,response_received_at=now()
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND status='dispatching'
                RETURNING request_attempt_id
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id, "execution": self.execution_id,
                "provider_request": provider_request_id, "response": response_id,
                "response_model": response_model, "stored": stored,
                "http_status": http_status, "tokens": max(0, tokens_used),
            })
            if updated != request_attempt_id:
                raise RuntimeError("provider request journal row was not dispatching")

    async def failed(self, request_attempt_id: UUID, *, error_type: str) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            await session.execute(text("""
                UPDATE agent_provider_requests SET status='failed',error_type=:error
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND status='dispatching'
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id,
                "execution": self.execution_id, "error": error_type[:128],
            })

    async def mark_retrieved(self, request_attempt_id: UUID) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            updated = await session.scalar(text("""
                UPDATE agent_provider_requests SET status='retrieved',retrieved_at=coalesce(retrieved_at,now())
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND status IN ('response_received','retrieved')
                  AND stored AND response_id IS NOT NULL
                RETURNING request_attempt_id
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id, "execution": self.execution_id,
            })
            if updated != request_attempt_id:
                raise RuntimeError("provider response is not eligible for retrieval acknowledgement")

    async def mark_unavailable(self, request_attempt_id: UUID, *, error_type: str) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            await session.execute(text("""
                UPDATE agent_provider_requests SET status='unavailable',error_type=:error
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND status IN ('response_received','retrieved')
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id,
                "execution": self.execution_id, "error": error_type[:128],
            })
