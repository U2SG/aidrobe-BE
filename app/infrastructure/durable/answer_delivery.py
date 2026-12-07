"""Resolve internal answer references only in the authorized owner read path."""
import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.answer_delivery import (
    SNAPSHOT_REF,
    AnswerSource,
    AnswerSpan,
    is_answer_span,
    uuid_string,
)
from app.infrastructure.durable.ledger import (
    LedgerEvent,
    LedgerIntegrityError,
    SnapshotUnavailable,
    set_tenant,
)


async def load_committed_answer(
    db: AsyncSession, owner: UUID, thread: str, run_id: str, commit: UUID,
    answer_id: str, source: AnswerSource, *, generation: UUID | None = None,
    message_id: str | None = None, through: int = 0,
) -> str:
    """Return exactly the immutable answer authorized by this domain receipt.

    Re-check ownership and the active Thread on every read, including archived
    replay. No provider response, prompt or unrelated session is used here.
    """
    await set_tenant(db, owner)
    try:
        answer = UUID(uuid_string(answer_id))
    except ValueError as exc:
        raise LedgerIntegrityError("canonical answer identity invalid") from exc
    params: dict[str, Any] = {
        "owner": owner, "thread": thread, "run": run_id, "commit": commit,
        "answer": answer,
        "answer_ref": json.dumps([{"aggregate_type": "ask_session", "aggregate_id": answer_id, "revision": 1}]),
    }
    query = """
        SELECT s.answer
        FROM agent_threads t
        JOIN users u ON u.id=t.owner_id
        JOIN agent_runs r ON (r.tenant_id,r.thread_id)=(t.tenant_id,t.thread_id)
        JOIN agent_domain_commits c ON (c.tenant_id,c.thread_id,c.run_id)=(r.tenant_id,r.thread_id,r.run_id)
        JOIN agent_thread_domains d ON (d.tenant_id,d.thread_id)=(t.tenant_id,t.thread_id)
        JOIN ask_conversations v ON v.id=d.conversation_id AND v.user_id=t.owner_id
        JOIN ask_sessions s ON s.id=:answer AND s.user_id=t.owner_id
        WHERE t.tenant_id=:owner AND t.owner_id=:owner AND t.thread_id=:thread
          AND t.product_code='aidrobe' AND t.status='active'
          AND u.deactivated_at IS NULL AND u.purged_at IS NULL
          AND r.run_id=:run AND r.principal_id=:owner
          AND c.domain_commit_id=:commit AND c.product_code='aidrobe' AND c.status='confirmed'
          AND c.domain_revisions @> CAST(:answer_ref AS jsonb)
          AND c.domain_revisions @> jsonb_build_array(jsonb_build_object(
                'aggregate_type','ask_conversation','aggregate_id',d.conversation_id::text))
          AND EXISTS (SELECT 1 FROM ask_messages m
                      WHERE m.conversation_id=v.id AND m.user_id=:owner
                        AND m.ask_session_id=s.id AND m.role='assistant' AND m.content=s.answer)
    """
    if generation is not None:
        query += " AND t.thread_generation=:generation"
        params["generation"] = generation
    if message_id is not None:
        if not 0 <= through <= source.chars:
            raise LedgerIntegrityError("canonical answer offset invalid")
        query += """
            AND EXISTS (SELECT 1 FROM agent_narratives n
                        WHERE n.tenant_id=:owner AND n.run_id=:run AND n.message_id=:message
                          AND n.text_sha256=:sha AND n.applied_chars>=:through)
        """
        params.update(message=message_id, sha=bytes.fromhex(source.sha256), through=through)
    value = (await db.execute(text(query), params)).scalar_one_or_none()
    if not isinstance(value, str) or not source.matches(value):
        raise LedgerIntegrityError("canonical answer unavailable or changed")
    return value


async def render_answer_events(
    db: AsyncSession, owner: UUID, thread: str, generation: UUID, events: list[LedgerEvent],
) -> list[dict[str, Any]]:
    """Hydrate one bounded delivery batch with one authority read per answer source.

    Live SSE/Protobuf flushes are capped at 8 events / 50 ms. Replays already
    operate on bounded pages. Grouping prevents a long answer from issuing one
    PostgreSQL transaction per text span while retaining an authorization
    check before each bounded batch is sent to the socket.
    """
    output = [event.payload for event in events]
    groups: dict[tuple[Any, ...], list[tuple[int, LedgerEvent, AnswerSpan]]] = {}
    for index, event in enumerate(events):
        if not is_answer_span(event.payload):
            continue
        try:
            span = AnswerSpan.parse(event.payload)
        except ValueError as exc:
            raise LedgerIntegrityError("invalid canonical answer event") from exc
        if event.thread_id != thread or event.domain_commit_id is None:
            raise LedgerIntegrityError("canonical answer event scope mismatch")
        key = (event.run_id, event.domain_commit_id, span.answer_id, span.source, span.message_id)
        groups.setdefault(key, []).append((index, event, span))

    for (run_id, commit_id, answer_id, source, message_id), group in groups.items():
        group.sort(key=lambda item: item[1].seq_id)
        for previous, current in zip(group, group[1:], strict=False):
            if current[2].start != previous[2].end:
                raise LedgerIntegrityError("canonical answer batch offsets are not contiguous")
        approved = await load_committed_answer(
            db, owner, thread, run_id, commit_id, answer_id, source,
            generation=generation, message_id=message_id, through=max(item[2].end for item in group),
        )
        for index, _, span in group:
            output[index] = {
                "type": "TEXT_MESSAGE_CONTENT", "messageId": message_id,
                "delta": approved[span.start:span.end],
            }
    return output


async def render_answer_event(
    db: AsyncSession, owner: UUID, thread: str, generation: UUID, event: LedgerEvent,
) -> dict[str, Any]:
    return (await render_answer_events(db, owner, thread, generation, [event]))[0]


async def render_snapshot_messages(
    db: AsyncSession, owner: UUID, thread: str, generation: UUID, messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    # Return copies; never persist hydrated plaintext in the generic projection.
    output = []
    for message in messages:
        if SNAPSHOT_REF not in message:
            output.append(message)
            continue
        try:
            ref = message[SNAPSHOT_REF]
            if (not isinstance(ref, dict)
                    or set(ref) != {"run_id", "commit_id", "answer_id", "source", "through"}
                    or message.get("role") != "assistant" or message.get("content") != ""
                    or not isinstance(ref["run_id"], str) or not ref["run_id"]
                    or not isinstance(message.get("id"), str) or not message["id"]):
                raise ValueError
            source = AnswerSource.parse(ref["source"])
            through = ref["through"]
            if type(through) is not int or not 0 < through <= source.chars:
                raise ValueError
            commit = UUID(uuid_string(ref["commit_id"]))
            answer_id = uuid_string(ref["answer_id"])
        except (ValueError, TypeError, KeyError) as exc:
            raise SnapshotUnavailable("canonical answer reference invalid") from exc
        approved = await load_committed_answer(
            db, owner, thread, ref["run_id"], commit, answer_id, source,
            generation=generation, message_id=message["id"], through=through,
        )
        visible = dict(message)
        visible.pop(SNAPSHOT_REF)
        visible["content"] = approved[:through]
        output.append(visible)
    return output
