"""Independent, tenant-scoped journal for external LLM request attempts."""

import hashlib
import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ask.task_plan import DesignerTaskPlan
from app.application.ask.visual_reference import ReferenceImageObservation
from app.application.durable.runtime import RunRef
from app.application.ports.llm_context import ProviderRequestRecorder, ToolReplayUnsafe
from app.infrastructure.durable.ledger import canonical_bytes, set_tenant


class DurableProviderRequestRecorder(ProviderRequestRecorder):
    """Commit provider request evidence independently of the domain transaction.

    The Ask transaction can roll back after a successful provider response.
    This journal therefore writes through its own short transaction. For tool
    rounds it stores only normalized function-call arguments and result hashes.
    Provider prose, full prompts and tool outputs are not persisted here. Tool
    arguments are bounded, tenant-scoped and cascade with the owning Run.
    """

    def __init__(self, factory: async_sessionmaker[AsyncSession], ref: RunRef, execution_id: UUID) -> None:
        self.factory = factory
        self.tenant_id = UUID(ref.tenant_id)
        self.run_id = ref.run_id
        self.execution_id = execution_id

    async def load_designer_task_plan(self) -> dict[str, Any] | None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            return await self.load_designer_task_plan_in_session(session)

    async def load_designer_task_plan_in_session(
        self, session: AsyncSession,
    ) -> dict[str, Any] | None:
        # The decision transaction already owns a tenant-scoped connection.
        # Read its immutable pinned plan without borrowing another pool slot.
        row = (await session.execute(text("""
            SELECT e.run_id,p.design_plan,p.design_plan_sha256
            FROM agent_tool_executions e
            LEFT JOIN agent_designer_task_plans p
              ON p.tenant_id=e.tenant_id
             AND p.tool_execution_id=e.tool_execution_id
             AND p.run_id=e.run_id
            WHERE e.tenant_id=:tenant AND e.tool_execution_id=:execution
              AND e.run_id=:run AND e.product_code='aidrobe' AND e.tool_name='aidrobe.ask'
        """), {
            "tenant": self.tenant_id, "execution": self.execution_id, "run": self.run_id,
        })).mappings().one_or_none()
        if row is None:
            raise RuntimeError("Designer task plan owner is missing")
        plan = row["design_plan"]
        digest = row["design_plan_sha256"]
        if plan is None and digest is None:
            return None
        if not isinstance(plan, dict) or not isinstance(digest, bytes) or len(digest) != 32:
            raise RuntimeError("pinned Designer task plan is incomplete")
        if hashlib.sha256(canonical_bytes(plan)).digest() != digest:
            raise RuntimeError("pinned Designer task plan checksum does not match")
        try:
            validated = DesignerTaskPlan.model_validate(plan)
        except Exception as exc:
            raise RuntimeError("pinned Designer task plan does not match its schema") from exc
        if validated.execution_id != str(self.execution_id):
            raise RuntimeError("pinned Designer task plan belongs to another execution")
        return validated.model_dump(mode="json")

    async def save_designer_task_plan(self, plan: dict[str, Any]) -> None:
        try:
            validated = DesignerTaskPlan.model_validate(plan)
        except Exception as exc:
            raise ValueError("Designer task plan schema is invalid") from exc
        if validated.execution_id != str(self.execution_id):
            raise ValueError("Designer task plan belongs to another execution")
        plan = validated.model_dump(mode="json")
        plan_bytes = canonical_bytes(plan)
        plan_json = plan_bytes.decode("utf-8")
        if len(plan_bytes) > 16_384:
            raise ValueError("Designer task plan exceeds storage limits")
        plan_sha256 = hashlib.sha256(plan_bytes).digest()
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            await session.execute(text("""
                INSERT INTO agent_designer_task_plans (
                    tenant_id,run_id,tool_execution_id,design_plan,design_plan_sha256
                )
                SELECT :tenant,:run,:execution,CAST(:plan AS jsonb),:digest
                FROM agent_tool_executions e
                WHERE e.tenant_id=:tenant AND e.tool_execution_id=:execution AND e.run_id=:run
                  AND e.product_code='aidrobe' AND e.tool_name='aidrobe.ask' AND e.status='in_flight'
                ON CONFLICT (tenant_id,tool_execution_id) DO NOTHING
            """), {
                "tenant": self.tenant_id, "run": self.run_id, "execution": self.execution_id,
                "plan": plan_json, "digest": plan_sha256,
            })
            stored = await session.scalar(text("""
                SELECT p.design_plan_sha256
                FROM agent_designer_task_plans p
                JOIN agent_tool_executions e
                  ON e.tenant_id=p.tenant_id AND e.tool_execution_id=p.tool_execution_id
                 AND e.run_id=p.run_id
                WHERE p.tenant_id=:tenant AND p.run_id=:run AND p.tool_execution_id=:execution
                  AND e.product_code='aidrobe' AND e.tool_name='aidrobe.ask' AND e.status='in_flight'
            """), {
                "tenant": self.tenant_id, "run": self.run_id, "execution": self.execution_id,
            })
            if stored != plan_sha256:
                raise RuntimeError("a different Designer task plan is already pinned to this Run")

    async def load_material_vision(self, sha256: str) -> tuple[ReferenceImageObservation, int] | None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            row = (await session.execute(text("""
                SELECT status,material_sha256,material_observation,material_observation_sha256,tokens_used
                FROM agent_provider_requests
                WHERE tenant_id=:tenant AND run_id=:run AND tool_execution_id=:execution
                  AND operation='material_vision' AND material_sha256=:sha
            """), {
                "tenant": self.tenant_id, "run": self.run_id, "execution": self.execution_id,
                "sha": bytes.fromhex(sha256),
            })).mappings().one_or_none()
        if row is None:
            return None
        payload = row["material_observation"]
        if (
            row["material_sha256"] != bytes.fromhex(sha256)
            or row["status"] not in {"response_received", "consumed"}
            or not isinstance(payload, dict)
            or row["material_observation_sha256"] != hashlib.sha256(canonical_bytes(payload)).digest()
        ):
            # An ambiguous dispatch is never repeated, even if a later activity
            # can otherwise recover a text tool round.
            raise ToolReplayUnsafe("reference image observation unavailable or inconsistent")
        try:
            return ReferenceImageObservation.model_validate(payload), int(row["tokens_used"])
        except (ValueError, TypeError) as exc:
            raise ToolReplayUnsafe("reference image checkpoint invalid") from exc

    async def start_material_vision(self, attempt: UUID, sha256: str, model: str) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            inserted = await session.scalar(text("""
                INSERT INTO agent_provider_requests(
                    tenant_id,request_attempt_id,run_id,tool_execution_id,provider,model,
                    operation,status,material_sha256
                )
                SELECT :tenant,:attempt,:run,:execution,'qwen',:model,
                       'material_vision','dispatching',:sha
                FROM agent_tool_executions e
                WHERE e.tenant_id=:tenant AND e.tool_execution_id=:execution AND e.run_id=:run
                  AND e.product_code='aidrobe' AND e.tool_name='aidrobe.ask' AND e.status='in_flight'
                ON CONFLICT DO NOTHING RETURNING request_attempt_id
            """), {
                "tenant": self.tenant_id, "attempt": attempt, "run": self.run_id,
                "execution": self.execution_id, "model": model, "sha": bytes.fromhex(sha256),
            })
            if inserted != attempt:
                raise ToolReplayUnsafe("reference image request already reserved or retired")

    async def complete_material_vision(
        self, attempt: UUID, observation: ReferenceImageObservation, tokens_used: int,
    ) -> None:
        payload = observation.model_dump(mode="json")
        data = canonical_bytes(payload)
        if len(data) > 8192:
            raise ValueError("material observation too large")
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            updated = await session.scalar(text("""
                UPDATE agent_provider_requests SET status='response_received',
                    material_observation=CAST(:payload AS jsonb),material_observation_sha256=:sha,
                    tokens_used=:tokens,http_status=200,response_received_at=now()
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND run_id=:run AND tool_execution_id=:execution
                  AND operation='material_vision' AND status='dispatching'
                RETURNING request_attempt_id
            """), {
                "tenant": self.tenant_id, "attempt": attempt, "run": self.run_id,
                "execution": self.execution_id, "payload": data.decode("utf-8"),
                "sha": hashlib.sha256(data).digest(), "tokens": max(0, tokens_used),
            })
            if updated != attempt:
                raise ToolReplayUnsafe("reference image response could not be checkpointed")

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
        round_number: int | None = None, assistant_message: dict[str, Any] | None = None,
        round_status: str | None = None, prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        if assistant_message is not None and (
            assistant_message.get("role") != "assistant" or assistant_message.get("content") != ""
        ):
            raise ValueError("tool-round checkpoint must omit provider prose")
        assistant_json = (
            json.dumps(assistant_message, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            if assistant_message is not None else None
        )
        if assistant_json is not None and len(assistant_json.encode()) > 16_384:
            raise ValueError("tool-round checkpoint exceeds storage limit")
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            updated = await session.scalar(text("""
                UPDATE agent_provider_requests SET status='response_received',
                    provider_request_id=:provider_request,response_id=:response,response_model=:response_model,
                    stored=:stored,http_status=:http_status,tokens_used=:tokens,
                    prompt_tokens=:prompt_tokens,completion_tokens=:completion_tokens,
                    round_number=coalesce(:round_number,round_number),
                    assistant_message=CASE
                        WHEN CAST(:assistant_message AS jsonb) IS NULL THEN assistant_message
                        ELSE CAST(:assistant_message AS jsonb)
                    END,
                    round_status=coalesce(:round_status,round_status),
                    response_received_at=now()
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND status='dispatching'
                RETURNING request_attempt_id
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id, "execution": self.execution_id,
                "provider_request": provider_request_id, "response": response_id,
                "response_model": response_model, "stored": stored,
                "http_status": http_status, "tokens": max(0, tokens_used),
                "prompt_tokens": max(0, prompt_tokens) if prompt_tokens is not None else None,
                "completion_tokens": max(0, completion_tokens) if completion_tokens is not None else None,
                "round_number": round_number, "assistant_message": assistant_json, "round_status": round_status,
            })
            if updated != request_attempt_id:
                raise RuntimeError("provider request journal row was not dispatching")

    async def record_tool_receipt(
        self, request_attempt_id: UUID, *, call_id: str, receipt: dict[str, Any],
    ) -> None:
        if not call_id or len(call_id) > 256:
            raise ValueError("tool call ID is invalid")
        allowed = {"tool", "status", "replay_policy", "result_sha256"}
        tool_name = receipt.get("tool")
        result_hash = receipt.get("result_sha256")
        if (
            set(receipt) != allowed or receipt.get("status") != "completed"
            or not isinstance(tool_name, str) or not tool_name or len(tool_name) > 80
            or not isinstance(result_hash, str) or len(result_hash) != 64
            or any(char not in "0123456789abcdef" for char in result_hash)
        ):
            raise ValueError("tool receipt shape is invalid")
        if receipt.get("replay_policy") not in {"reexecute", "fail_closed"}:
            raise ValueError("tool receipt replay policy is invalid")
        receipt_json = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(receipt_json.encode()) > 2_048:
            raise ValueError("tool receipt exceeds storage limit")
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            updated = await session.scalar(text("""
                UPDATE agent_provider_requests
                SET tool_receipts=jsonb_set(
                    coalesce(tool_receipts,'{}'::jsonb), ARRAY[:call_id]::text[],
                    CAST(:receipt AS jsonb), true
                )
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND operation='tool_round'
                  AND status IN ('response_received','retrieved')
                  AND round_status IN ('tool_calls_pending','tools_completed')
                RETURNING request_attempt_id
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id, "execution": self.execution_id,
                "call_id": call_id, "receipt": receipt_json,
            })
            if updated != request_attempt_id:
                raise RuntimeError("provider tool round is not checkpointable")

    async def complete_tool_round(self, request_attempt_id: UUID) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            updated = await session.scalar(text("""
                UPDATE agent_provider_requests SET round_status='tools_completed'
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND operation='tool_round'
                  AND status IN ('response_received','retrieved')
                  AND round_status IN ('tool_calls_pending','tools_completed')
                RETURNING request_attempt_id
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id, "execution": self.execution_id,
            })
            if updated != request_attempt_id:
                raise RuntimeError("provider tool round could not be completed")

    async def load_tool_rounds(self) -> list[dict[str, Any]]:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            rows = (await session.execute(text("""
                SELECT request_attempt_id,provider,model,round_number,response_id,stored,assistant_message,
                       tool_receipts,round_status,tokens_used,prompt_tokens,completion_tokens
                FROM agent_provider_requests
                WHERE tenant_id=:tenant AND tool_execution_id=:execution
                  AND operation='tool_round' AND status IN ('response_received','retrieved')
                  AND assistant_message IS NOT NULL AND round_number IS NOT NULL
                ORDER BY round_number
            """), {"tenant": self.tenant_id, "execution": self.execution_id})).mappings().all()
            return [dict(row) for row in rows]

    async def failed(
        self, request_attempt_id: UUID, *, error_type: str, tokens_used: int | None = None,
    ) -> None:
        async with self.factory.begin() as session:
            await set_tenant(session, self.tenant_id)
            await session.execute(text("""
                UPDATE agent_provider_requests SET status='failed',error_type=:error,
                    tokens_used=coalesce(:tokens,tokens_used)
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
                  AND tool_execution_id=:execution AND status='dispatching'
            """), {
                "tenant": self.tenant_id, "attempt": request_attempt_id,
                "execution": self.execution_id, "error": error_type[:128],
                "tokens": max(0, tokens_used) if tokens_used is not None else None,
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
