"""A transaction-scoped PostgreSQL event ledger. Callers own commit/rollback."""

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.answer_delivery import AnswerSpan, is_answer_span
from app.application.durable.protocol import validate_event
from app.application.durable.publication import authorize_public_event, next_projection
from app.config.settings import get_settings
from app.infrastructure.durable import ledger_telemetry as otel

MAX_BATCH_COUNT = 128
MAX_BATCH_BYTES = 1024 * 1024
MAX_SEQ = (1 << 63) - 1


class ThreadUnavailable(LookupError):
    pass


class ExpiredCursor(ValueError):
    pass


class AheadCursor(ValueError):
    pass


class LedgerIntegrityError(RuntimeError):
    pass


class SnapshotUnavailable(RuntimeError):
    pass


def _normalize(value: Any) -> Any:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        if value.is_integer():
            return int(value)
    elif isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("JSON object keys must be strings")
        return {key: _normalize(item) for key, item in value.items()}
    elif isinstance(value, list):
        return [_normalize(item) for item in value]
    return value


def canonical_bytes(value: Any) -> bytes:
    """Ledger canonicalization v1. Normalize integral floats and negative zero across a JSONB round trip."""
    return json.dumps(_normalize(value), ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class PendingEvent:
    run_id: str
    payload: dict[str, Any]
    domain_commit_id: UUID | None = None


@dataclass(frozen=True)
class LedgerEvent:
    thread_id: str
    seq_id: int
    run_id: str
    payload: dict[str, Any]
    domain_commit_id: UUID | None
    created_at: datetime
    payload_sha256: bytes


async def set_tenant(session: AsyncSession, tenant_id: UUID) -> None:
    await session.execute(text("SELECT set_config('durable.tenant_id', :scope, true)"), {"scope": str(tenant_id)})


async def append(
    session: AsyncSession, tenant_id: UUID, thread_id: str, event: PendingEvent, *, expected_epoch: int = 0,
) -> int:
    return (await append_batch(session, tenant_id, thread_id, [event], expected_epoch=expected_epoch))[0]


@otel.tracer.start_as_current_span("durable.ledger.append_batch", record_exception=False, set_status_on_exception=False)
async def append_batch(
    session: AsyncSession, tenant_id: UUID, thread_id: str, events: Sequence[PendingEvent], *, expected_epoch: int = 0,
) -> list[int]:
    if not 0 < len(events) <= MAX_BATCH_COUNT:
        raise ValueError("invalid event batch size")
    batch: list[dict[str, Any]] = []
    internal_spans: list[AnswerSpan] = []
    for event in events:
        payload = validate_event(event.payload)
        if is_answer_span(payload):
            # Internal spans can only be appended as one bounded, contiguous
            # answer batch with a single confirmed domain receipt.
            if event.domain_commit_id is None:
                raise ValueError("internal answer span requires a domain receipt")
            internal_spans.append(AnswerSpan.parse(payload))
        else:
            authorize_public_event(payload)
        if payload.get("threadId", thread_id) != thread_id or payload.get("runId", event.run_id) != event.run_id:
            raise ValueError("event routing identity mismatch")
        digest = hashlib.sha256(canonical_bytes(payload)).hexdigest()
        batch.append({"run_id": event.run_id, "payload": payload, "digest": digest,
                      "commit_id": str(event.domain_commit_id) if event.domain_commit_id else None})
    for index, entry in enumerate(batch):
        payload = entry["payload"]
        if (
            payload.get("activityType") == "aidrobe.ask_evidence"
            and payload.get("content", {}).get("stage") == "selected_comparison"
        ):
            previous = batch[index - 1] if index else None
            if (
                previous is None or previous["payload"]["type"] != "STATE_SNAPSHOT"
                or entry["commit_id"] is None or entry["commit_id"] != previous["commit_id"]
                or entry["run_id"] != previous["run_id"]
                or payload["messageId"] != f'{entry["run_id"]}/activity/selected_comparison'
            ):
                raise ValueError("selected comparison requires its confirmed answer state in the same batch")
            snapshot = previous["payload"].get("snapshot", {})
            aidrobe = snapshot.get("aidrobe", {}) if isinstance(snapshot, dict) else {}
            if not isinstance(aidrobe, dict) or not aidrobe.get("item_ids"):
                raise ValueError("selected comparison requires a nonempty committed outfit")
    encoded = canonical_bytes(batch)
    if len(encoded) > MAX_BATCH_BYTES:
        raise ValueError("event batch exceeds byte limit")
    await set_tenant(session, tenant_id)
    args = {"tenant": tenant_id, "thread": thread_id, "n": len(events), "epoch": expected_epoch,
            "region": get_settings().DURABLE_REGION}
    if internal_spans:
        if len(internal_spans) != len(events):
            raise ValueError("internal answer spans cannot be mixed with public events")
        first_span = internal_spans[0]
        first_event = events[0]
        previous_end = first_span.start
        for pending, span in zip(events, internal_spans, strict=True):
            if (pending.run_id != first_event.run_id or pending.domain_commit_id != first_event.domain_commit_id
                    or span.message_id != first_span.message_id or span.answer_id != first_span.answer_id
                    or span.source != first_span.source or span.start != previous_end):
                raise ValueError("internal answer batch must share authority and contiguous offsets")
            previous_end = span.end
        # The narrative's offset is updated in this same transaction, AFTER
        # append. Reject a substituted commit, message, digest or first offset.
        authority = await session.scalar(text("""
            SELECT 1 FROM agent_narratives n
            JOIN agent_domain_commits c ON (c.tenant_id,c.run_id)=(n.tenant_id,n.run_id)
            JOIN agent_runs r ON (r.tenant_id,r.thread_id,r.run_id)=(c.tenant_id,c.thread_id,c.run_id)
            JOIN agent_threads t ON (t.tenant_id,t.thread_id)=(r.tenant_id,r.thread_id)
            JOIN users u ON u.id=t.owner_id
            WHERE n.tenant_id=:tenant AND c.thread_id=:thread AND n.run_id=:run
              AND c.domain_commit_id=:commit AND c.product_code='aidrobe' AND c.status='confirmed'
              AND t.owner_id=:tenant AND t.product_code='aidrobe' AND t.status='active'
              AND r.principal_id=:tenant AND u.deactivated_at IS NULL AND u.purged_at IS NULL
              AND n.message_id=:message AND n.text_sha256=:sha AND n.applied_chars=:start AND NOT n.finished
              AND c.domain_revisions @> CAST(:answer_ref AS jsonb)
        """), {**args, "run": first_event.run_id, "commit": first_event.domain_commit_id,
               "message": first_span.message_id, "sha": bytes.fromhex(first_span.source.sha256),
               "start": first_span.start, "answer_ref": json.dumps([{
                   "aggregate_type": "ask_session", "aggregate_id": first_span.answer_id, "revision": 1,
               }])})
        if authority is None:
            raise LedgerIntegrityError("internal answer span lacks authority")
    projected: dict[str, Any] | None = None
    last_state = 0
    state_events = [
        (i, e.payload) for i, e in enumerate(events) if e.payload["type"] in {"STATE_SNAPSHOT", "STATE_DELTA"}
    ]
    if state_events:
        # Lock before inspecting the patch base. A validation error occurs before any cursor allocation.
        await session.execute(text("""
            SELECT 1 FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread FOR UPDATE
        """), args)
        projected = await session.scalar(text("""
            SELECT projection FROM agent_projection_heads WHERE tenant_id=:tenant AND thread_id=:thread
        """), args)
        for last_state, payload in state_events:
            projected = next_projection(projected, payload)
            commit = projected["com.example.durable"].get("domain_commit")
            reference = events[last_state].domain_commit_id
            if commit is not None:
                if reference is None or str(reference) != commit["id"]:
                    raise ValueError("domain commit reference mismatch")
                authority = (await session.execute(text("""
                    SELECT status,domain_revisions FROM agent_domain_commits
                    WHERE tenant_id=:tenant AND thread_id=:thread AND domain_commit_id=:commit
                      AND product_code='aidrobe'
                """), {**args, "commit": reference})).mappings().one_or_none()
                if (authority is None or authority["status"] != commit["status"]
                        or authority["domain_revisions"] != commit["domain_revisions"]):
                    raise ValueError("domain commit requires a matching authority receipt")
            elif reference is not None:
                raise ValueError("domain commit reference without projection")
    last = (await session.execute(text("""
        UPDATE agent_threads SET latest_seq_id=latest_seq_id+:n, updated_at=clock_timestamp()
        WHERE tenant_id=:tenant AND thread_id=:thread AND lease_epoch=:epoch AND home_region=:region AND status='active'
        RETURNING latest_seq_id
    """), args)).scalar_one_or_none()
    if last is None:
        raise ThreadUnavailable("thread missing, inactive or region fenced")
    first = int(last) - len(events) + 1
    await session.execute(text("""
        WITH inserted AS (
            INSERT INTO agent_event_log (tenant_id, thread_id, seq_id, run_id, subagent_run_id, event_type,
                                         domain_commit_id, payload, payload_sha256)
            SELECT :tenant,:thread,CAST(:first AS bigint) + ord - 1,e->>'run_id',e->'payload'->>'subagentRunId',
                   e->'payload'->>'type',CAST(e->>'commit_id' AS uuid),e->'payload',decode(e->>'digest','hex')
            FROM jsonb_array_elements(CAST(:events AS jsonb)) WITH ORDINALITY b(e, ord)
            ORDER BY ord
            RETURNING tenant_id,thread_id,seq_id
        )
        INSERT INTO agent_event_outbox (tenant_id,thread_id,seq_id)
        SELECT tenant_id,thread_id,seq_id FROM inserted
    """), {**args, "first": first, "events": encoded.decode()})
    await session.execute(text("""
        INSERT INTO agent_thread_dispatch_state (tenant_id,thread_id) VALUES (:tenant,:thread)
        ON CONFLICT (tenant_id,thread_id) DO NOTHING
    """), args)
    if projected is not None:
        await session.execute(text("""
            INSERT INTO agent_projection_heads (tenant_id,thread_id,through_seq_id,projection)
            VALUES (:tenant,:thread,:seq,CAST(:projection AS jsonb))
            ON CONFLICT (tenant_id,thread_id) DO UPDATE SET through_seq_id=excluded.through_seq_id,
                projection=excluded.projection
        """), {**args, "seq": first + last_state, "projection": canonical_bytes(projected).decode()})
    otel.batch_events.record(len(events))
    otel.batch_bytes.record(len(encoded))
    return list(range(first, int(last) + 1))


async def cursor_bounds(
    session: AsyncSession, tenant_id: UUID, thread_id: str, after_seq: int, thread_generation: UUID | None = None,
) -> tuple[int, UUID]:
    await set_tenant(session, tenant_id)
    bounds = (await session.execute(text("""
        SELECT archived_through_seq,latest_seq_id,thread_generation FROM agent_threads
        WHERE tenant_id=:tenant AND thread_id=:thread AND status='active'
    """), {"tenant": tenant_id, "thread": thread_id})).one_or_none()
    if bounds is None or (thread_generation is not None and bounds.thread_generation != thread_generation):
        raise ThreadUnavailable("thread unavailable")
    if not 0 <= after_seq <= bounds.latest_seq_id:
        otel.cursor_rejects.add(1, {"reason": "ahead"})
        raise AheadCursor("cursor outside committed sequence")
    if after_seq < bounds.archived_through_seq:
        otel.cursor_rejects.add(1, {"reason": "expired"})
        raise ExpiredCursor("cursor_expired")
    return int(bounds.latest_seq_id), bounds.thread_generation


async def check_cursor(session: AsyncSession, tenant_id: UUID, thread_id: str, after_seq: int) -> int:
    high, _ = await cursor_bounds(session, tenant_id, thread_id, after_seq)
    return high


async def read_page(
    session: AsyncSession, tenant_id: UUID, thread_id: str, after_seq: int, *, through_seq: int | None = None,
    limit: int = MAX_BATCH_COUNT, thread_generation: UUID | None = None,
) -> list[LedgerEvent]:
    if not 1 <= limit <= 1024:
        raise ValueError("invalid page size")
    high, generation = await cursor_bounds(session, tenant_id, thread_id, after_seq, thread_generation)
    end = min(high, through_seq if through_seq is not None else high, after_seq + limit)
    if end <= after_seq:
        return []
    rows = (await session.execute(text("""
        SELECT e.thread_id,e.seq_id,e.run_id,e.payload,e.domain_commit_id,e.created_at,e.payload_sha256
        FROM agent_event_log e JOIN agent_threads t USING (tenant_id,thread_id)
        WHERE e.tenant_id=:tenant AND e.thread_id=:thread AND e.seq_id>:after AND e.seq_id<=:end
          AND t.thread_generation=:generation AND t.status='active'
        ORDER BY e.seq_id
    """), {"tenant": tenant_id, "thread": thread_id, "after": after_seq, "end": end,
           "generation": generation})).mappings().all()
    if len(rows) != end - after_seq:
        # READ COMMITTED permits verified pruning between the bounds and page queries.
        await cursor_bounds(session, tenant_id, thread_id, after_seq, generation)
        raise LedgerIntegrityError("committed page is incomplete")
    for row in rows:
        if hashlib.sha256(canonical_bytes(row["payload"])).digest() != row["payload_sha256"]:
            raise LedgerIntegrityError("committed event checksum mismatch")
    return [
        LedgerEvent(row["thread_id"], row["seq_id"], row["run_id"], row["payload"], row["domain_commit_id"],
                    row["created_at"], row["payload_sha256"]) for row in rows
    ]


async def save_snapshot(
    session: AsyncSession, tenant_id: UUID, thread_id: str, *, through_seq_id: int, projection_version: str,
    state_projection: dict[str, Any], messages_projection: list[dict[str, Any]], domain_watermarks: dict[str, Any],
    recovery_projection: dict[str, Any] | None = None,
) -> None:
    await check_cursor(session, tenant_id, thread_id, through_seq_id)
    values = dict(state_projection=state_projection, messages_projection=messages_projection,
                  domain_watermarks=domain_watermarks, recovery_projection=recovery_projection)
    digest = hashlib.sha256(canonical_bytes({"through_seq_id": through_seq_id,
                                             "projection_version": projection_version, **values})).digest()
    await session.execute(text("""
        INSERT INTO agent_thread_snapshots (tenant_id,thread_id,through_seq_id,projection_version,
            state_projection,messages_projection,domain_watermarks,recovery_projection,projection_sha256)
        VALUES (:tenant,:thread,:seq,:ver,CAST(:state_projection AS jsonb),CAST(:messages_projection AS jsonb),
                CAST(:domain_watermarks AS jsonb),CAST(:recovery_projection AS jsonb),:digest)
        ON CONFLICT (tenant_id,thread_id,through_seq_id) DO NOTHING
    """), {"tenant": tenant_id, "thread": thread_id, "seq": through_seq_id, "ver": projection_version, "digest": digest,
           **{name: None if value is None else canonical_bytes(value).decode() for name, value in values.items()}})
    existing = (await session.execute(text("""
        SELECT projection_sha256 FROM agent_thread_snapshots
        WHERE tenant_id=:tenant AND thread_id=:thread AND through_seq_id=:seq
    """), {"tenant": tenant_id, "thread": thread_id, "seq": through_seq_id})).scalar_one()
    if digest != existing:
        raise LedgerIntegrityError("conflicting snapshots at one cursor")


async def materialize_snapshot(session: AsyncSession, tenant_id: UUID, thread_id: str) -> dict[str, Any]:
    from app.infrastructure.durable.ledger_projection import rebuild

    return await rebuild(session, tenant_id, thread_id)
