"""Resolve one retained reference set from existing committed Run evidence."""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.material_scope import MaterialScope, read_material_scope
from app.application.ask.materials import (
    AskMaterial,
    MaterialInputError,
    material_preparation_evidence,
    material_references,
    read_ask_materials,
    reference_images,
)
from app.application.ask.visual_reference import ReferenceImageObservation
from app.config.settings import get_settings
from app.infrastructure.durable.ledger import canonical_bytes


@dataclass(frozen=True)
class RetainedMaterials:
    run_id: str
    input_run_id: str
    created_at: datetime
    materials: tuple[AskMaterial, ...]
    observations: dict[str, ReferenceImageObservation]

    def public_summary(self) -> dict[str, Any]:
        counts = material_preparation_evidence(self.materials)
        counts.pop("stage", None)
        return {"source_run_id": self.run_id, "available": True, **counts}


async def source_pointer(db: AsyncSession, owner: UUID, thread: str) -> tuple[str, str] | None:
    row = (await db.execute(text("""
        SELECT d.material_source_run_id,d.material_input_run_id FROM agent_thread_domains d
        JOIN ask_conversations c ON c.id=d.conversation_id AND c.user_id=:owner
        WHERE d.tenant_id=:owner AND d.thread_id=:thread
    """), {"owner": owner, "thread": thread})).one_or_none()
    if row is None or row[0] is None:
        return None
    return str(row[0]), str(row[1])


async def load_retained_materials(
    db: AsyncSession, owner: UUID, thread: str, expected_source: str,
) -> RetainedMaterials:
    # No source can be selected by merely knowing an old Run ID. Only the
    # current pointer, current owned conversation, confirmed answer and
    # unchanged reset boundary authorize this private read.
    rows = (await db.execute(text("""
        SELECT r.run_id, i.run_id AS input_run_id, i.created_at AS input_created_at, i.run_input, s.context,
               e.tool_execution_id
        FROM agent_thread_domains d
        JOIN ask_conversations c ON c.id=d.conversation_id AND c.user_id=:owner
        JOIN users u ON u.id=:owner AND u.deactivated_at IS NULL AND u.purged_at IS NULL
        JOIN agent_threads t ON t.tenant_id=d.tenant_id AND t.thread_id=d.thread_id
          AND t.owner_id=:owner AND t.status='active'
        JOIN agent_runs r ON r.tenant_id=d.tenant_id AND r.thread_id=d.thread_id
          AND r.run_id=d.material_source_run_id AND r.principal_id=:owner AND r.status='completed'
        JOIN agent_runs i ON i.tenant_id=d.tenant_id AND i.thread_id=d.thread_id
          AND i.run_id=d.material_input_run_id AND i.principal_id=:owner
        JOIN agent_tool_executions e ON e.tenant_id=r.tenant_id AND e.run_id=r.run_id
          AND e.tool_name='aidrobe.ask' AND e.product_code='aidrobe' AND e.status='completed'
        JOIN agent_domain_commits dc ON dc.tenant_id=r.tenant_id AND dc.thread_id=r.thread_id
          AND dc.run_id=r.run_id AND dc.product_code='aidrobe' AND dc.status='confirmed'
        JOIN ask_sessions s ON s.id::text=e.result_ref AND s.user_id=:owner
        JOIN ask_messages m ON m.ask_session_id=s.id AND m.role='assistant'
          AND m.conversation_id=c.id AND m.user_id=:owner
          AND dc.domain_revisions @> jsonb_build_array(
              jsonb_build_object('aggregate_type','ask_conversation','aggregate_id',c.id::text),
              jsonb_build_object('aggregate_type','ask_session','aggregate_id',s.id::text)
          )
        WHERE d.tenant_id=:owner AND d.thread_id=:thread AND d.material_source_run_id=:source
          AND (u.memory_context_reset_at IS NULL OR i.created_at > u.memory_context_reset_at)
        LIMIT 2
    """), {"owner": owner, "thread": thread, "source": expected_source})).mappings().all()
    if len(rows) != 1:
        raise MaterialInputError("retained material source unavailable")
    row = rows[0]
    source = row["run_input"]
    try:
        materials = read_ask_materials(source["messages"][-1]["content"])
        command = read_material_scope(source, materials)
        if command is None or command.mode != "retain":
            raise MaterialInputError("source was not retained")
        refs = material_references(materials)
        if not refs or row["context"].get("material_references") != refs:
            raise MaterialInputError("material source checksum mismatch")
        images = reference_images(materials)
        if len(images) > 1 and not get_settings().ENABLE_DURABLE_ASK_MULTI_IMAGE_MATERIALS:
            raise MaterialInputError("multiple image references unavailable")
        receipts = (await db.execute(text("""
            SELECT status,material_sha256,material_observation,material_observation_sha256
            FROM agent_provider_requests
            WHERE tenant_id=:owner AND run_id=:source AND tool_execution_id=:execution
              AND operation='material_vision' LIMIT 3
        """), {"owner": owner, "source": row["run_id"], "execution": row["tool_execution_id"]})).mappings().all()
        if len(receipts) != len(images):
            raise MaterialInputError("retained visual evidence incomplete")
        observations: dict[str, ReferenceImageObservation] = {}
        expected = {image.sha256 for image in images}
        for receipt in receipts:
            digest = bytes(receipt["material_sha256"]).hex()
            payload = receipt["material_observation"]
            if (
                digest not in expected or digest in observations or receipt["status"] != "consumed"
                or not isinstance(payload, dict)
                or receipt["material_observation_sha256"] != hashlib.sha256(canonical_bytes(payload)).digest()
            ):
                raise MaterialInputError("retained visual evidence unavailable")
            observed = ReferenceImageObservation.model_validate(payload)
            if not observed.usable:
                raise MaterialInputError("retained visual evidence unusable")
            observations[digest] = observed
        if set(observations) != expected:
            raise MaterialInputError("retained visual evidence identity mismatch")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise MaterialInputError("retained material source invalid") from exc
    return RetainedMaterials(
        str(row["run_id"]), str(row["input_run_id"]), row["input_created_at"], materials, observations,
    )


async def apply_material_scope(
    db: AsyncSession, owner: UUID, thread: str, command: MaterialScope,
    *, run_id: str, input_run_id: str,
) -> None:
    # Caller already holds the per-Thread decision advisory lock; User and
    # conversation commit fences were checked before this short update.
    changed = await db.scalar(text("""
        UPDATE agent_thread_domains
        SET material_source_run_id=:source,material_input_run_id=:input
        WHERE tenant_id=:owner AND thread_id=:thread
          AND material_source_run_id IS NOT DISTINCT FROM CAST(:expected AS text)
        RETURNING thread_id
    """), {
        "owner": owner, "thread": thread, "expected": command.expected_source,
        "source": run_id if command.mode == "retain" else None,
        "input": input_run_id if command.mode == "retain" else None,
    })
    if changed != thread:
        raise MaterialInputError("material source changed")
