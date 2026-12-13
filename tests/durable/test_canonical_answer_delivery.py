"""Canonical answer delivery: owner-only plaintext, exact replay, no second provider call."""
import asyncio
import json
from contextlib import aclosing
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from temporalio.testing import ActivityEnvironment

from app.application.durable.answer_delivery import (
    CAPABILITY,
    READER_CAPABILITY,
    SNAPSHOT_REF,
    SPAN_BATCH_COUNT,
    SPAN_CHARS,
    AnswerSource,
    AnswerSpan,
    is_answer_span,
)
from app.application.durable.plugin import DomainCommitStatus, VerifiedDecision
from app.application.durable.protocol import DURABLE_PROTO, SSE, STANDARD_PROTO, encode_durable, encode_standard
from app.application.durable.publication import authorize_public_event
from app.application.users.durable_data import erase_durable_data
from app.config.settings import get_settings
from app.infrastructure.durable.answer_delivery import (
    render_answer_event,
    render_answer_events,
    render_snapshot_messages,
)
from app.infrastructure.durable.control import cancel
from app.infrastructure.durable.ledger import (
    LedgerIntegrityError,
    PendingEvent,
    append,
    materialize_snapshot,
    read_page,
)
from app.infrastructure.durable.ledger_projection import verify_archive_replay
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.ask_conversation import AskConversation, AskMessage
from app.infrastructure.persistence.models.ask_session import AskSession
from app.main import create_app
from app.presentation.api import durable
from tests.durable.test_runtime_effects import _admit

ANSWER = ("OWNER_ONLY_SENTINEL · 深圳 · 白色衬衫 👕；Choose a light layer.\n" * 100).strip()


class SavedAnswerPlugin:
    product_code = "aidrobe"

    def __init__(self):
        self.invocations = 0
        self.answer_id = uuid4()
        self.conversation_id = uuid4()
        self.commit_id = uuid4()

    async def decide(self, session, ref, principal_id, question, preconditions, execution_id):
        self.invocations += 1
        session.add(AskConversation(id=self.conversation_id, user_id=principal_id, message_count=1))
        session.add(AskSession(id=self.answer_id, user_id=principal_id, question=question, answer=ANSWER,
                               item_refs=[], tokens_used=12))
        await session.flush()
        session.add(AskMessage(id=uuid4(), conversation_id=self.conversation_id, user_id=principal_id,
                               ask_session_id=self.answer_id, role="assistant", content=ANSWER))
        await session.flush()
        await session.execute(text("""
            INSERT INTO agent_thread_domains(tenant_id,thread_id,conversation_id)
            VALUES (:tenant,:thread,:conversation)
        """), {"tenant": UUID(ref.tenant_id), "thread": ref.thread_id, "conversation": self.conversation_id})
        source = AnswerSource.from_text(ANSWER)
        assert source is not None
        return VerifiedDecision(
            str(self.answer_id), [], [
                {"aggregate_type": "ask_conversation", "aggregate_id": str(self.conversation_id), "revision": 0},
                {"aggregate_type": "ask_session", "aggregate_id": str(self.answer_id), "revision": 1},
            ], "zh-CN", 12, self.commit_id, DomainCommitStatus.CONFIRMED, answer_source=source,
        )


def no_echo_provider():
    raise AssertionError("canonical delivery must not dispatch a second provider request")


async def _lose_first_span(runtime, env, ref, monkeypatch):
    original = runtime._append_canonical_span_batch

    async def lost_ack(*args, **kwargs):
        result = await original(*args, **kwargs)
        if result == (None, False):
            raise RuntimeError("worker lost after committed span batch")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "_append_canonical_span_batch", lost_ack)
        with pytest.raises(RuntimeError, match="worker lost"):
            await env.run(runtime.narrate, ref)


def test_internal_span_never_qualifies_as_public_custom():
    source = AnswerSource.from_text(ANSWER)
    assert source is not None
    span = AnswerSpan("message", str(uuid4()), source, 0, SPAN_CHARS).event()
    assert AnswerSpan.parse(span).source == source
    assert not source.matches(ANSWER + "changed")
    assert AnswerSource.from_text("x" * (64 * 1024 + 1)) is None
    with pytest.raises(ValueError, match="unregistered"):
        authorize_public_event(span)
    for change in ({"start": True}, {"start": -1}, {"end": SPAN_CHARS + 1}, {"raw": ANSWER}):
        with pytest.raises(ValueError):
            AnswerSpan.parse({**span, "value": {**span["value"], **change}})


async def test_canonical_answer_recovers_exact_owner_visible_text_without_plaintext_copies(postgres_url, monkeypatch):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    plugin = SavedAnswerPlugin()
    runtime = RuntimeActivities(factory, plugin, narrative_llm=no_echo_provider)
    env = ActivityEnvironment()
    monkeypatch.setattr(durable, "AsyncSessionLocal", factory)
    monkeypatch.setattr(durable, "get_redis_client", lambda: None)
    monkeypatch.setattr(get_settings(), "ENABLE_ASK_AIDROBE", True)
    monkeypatch.setattr(get_settings(), "LLM_PROVIDER", "qwen")
    monkeypatch.setattr(get_settings(), "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED", True)
    try:
        ref = await _admit(factory)
        owner = UUID(ref.tenant_id)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        await _lose_first_span(runtime, env, ref, monkeypatch)
        async with runtime.transaction(ref) as db:
            generation = await db.scalar(text("""
                SELECT thread_generation FROM agent_threads WHERE tenant_id=:owner AND thread_id=:thread
            """), {"owner": owner, "thread": ref.thread_id})
            partial = await read_page(db, owner, ref.thread_id, 0)
            spans = [e for e in partial if is_answer_span(e.payload)]
            assert len(spans) == SPAN_BATCH_COUNT
            first = spans[0]
            assert AnswerSpan.parse(first.payload).end == SPAN_CHARS
            with pytest.raises(LedgerIntegrityError, match="must be resolved"):
                durable.replay_frame(first)
            with pytest.raises(LedgerIntegrityError, match="authority"):
                await append(db, owner, ref.thread_id, PendingEvent(ref.run_id, first.payload, plugin.commit_id))
            snap = await materialize_snapshot(db, owner, ref.thread_id)
            msg = snap["messages_projection"][-1]
            assert msg["content"] == "" and msg[SNAPSHOT_REF]["through"] == SPAN_CHARS * SPAN_BATCH_COUNT
            visible = await render_snapshot_messages(db, owner, ref.thread_id, generation, snap["messages_projection"])
            assert visible[-1]["content"] == ANSWER[:SPAN_CHARS * SPAN_BATCH_COUNT]
            assert SNAPSHOT_REF not in visible[-1]

        # Recover from the durable offset on a fresh worker; neither business
        # decision nor narrative provider is re-dispatched.
        replacement = RuntimeActivities(factory, plugin, narrative_llm=no_echo_provider)
        assert await env.run(replacement.narrate, ref) == "committed"
        assert await env.run(replacement.narrate, ref) == "committed"
        assert await env.run(replacement.settle, ref, "committed") == "completed"
        assert plugin.invocations == 1
        async with runtime.transaction(ref) as db:
            frames = await read_page(db, owner, ref.thread_id, 0)
            progress = [e.payload for e in frames if e.payload["type"] == "ACTIVITY_SNAPSHOT"]
            progress_stages = [event["content"]["stage"] for event in progress]
            assert progress_stages == [
                "preparing", "consulting_wardrobe", "generating_narrative", "completed",
            ]
            assert len({event["messageId"] for event in progress}) == len(progress), (
                "Each stage must keep its own projection identity so Snapshot resync preserves the process trail"
            )
            spans = [e for e in frames if is_answer_span(e.payload)]
            assert len(spans) > 1
            parsed = [AnswerSpan.parse(e.payload) for e in spans]
            assert [s.start for s in parsed] == [0, *[s.end for s in parsed[:-1]]]
            assert parsed[-1].end == len(ANSWER)
            authority_reads = 0

            def count_authority_read(connection, cursor, statement, parameters, context, executemany):
                nonlocal authority_reads
                if "SELECT s.answer" in statement:
                    authority_reads += 1

            sa_event.listen(pg.sync_engine, "before_cursor_execute", count_authority_read)
            try:
                rendered = await render_answer_events(db, owner, ref.thread_id, generation, frames)
            finally:
                sa_event.remove(pg.sync_engine, "before_cursor_execute", count_authority_read)
            assert authority_reads == 1, "All spans for one answer in a delivery batch share one authority read"
            assert "".join(e["delta"] for e in rendered if e["type"] == "TEXT_MESSAGE_CONTENT") == ANSWER
            assert sum(e["type"] == "TEXT_MESSAGE_START" for e in rendered) == 1
            assert sum(e["type"] == "TEXT_MESSAGE_END" for e in rendered) == 1
            assert all("OWNER_ONLY_SENTINEL" not in json.dumps(e.payload, ensure_ascii=False) for e in frames)
            state = await db.scalar(text("""
                SELECT state FROM agent_checkpoints WHERE tenant_id=:owner AND run_id=:run AND state->>'next'='narrate'
            """), {"owner": owner, "run": ref.run_id})
            assert "narrative" not in state and state["answer_source"] == parsed[0].source.as_dict()
            assert "OWNER_ONLY_SENTINEL" not in json.dumps(state, ensure_ascii=False)
            assert not await db.scalar(text("""
                SELECT 1 FROM async_jobs WHERE user_id=:owner AND idempotency_key LIKE 'durable.narrate:%'
            """), {"owner": owner})
            snap = await materialize_snapshot(db, owner, ref.thread_id)
            assert "OWNER_ONLY_SENTINEL" not in json.dumps(snap, ensure_ascii=False)
            visible = await render_snapshot_messages(db, owner, ref.thread_id, generation, snap["messages_projection"])
            assert visible[-1]["content"] == ANSWER
            assert SNAPSHOT_REF not in visible[-1]
            # Archive replay computes the same reference-only projection.
            await verify_archive_replay(db, owner, ref.thread_id, 0, frames)
            archive_head = await db.scalar(text("""
                SELECT snapshot FROM agent_archive_replay_heads WHERE tenant_id=:owner AND thread_id=:thread
            """), {"owner": owner, "thread": ref.thread_id})
            assert "OWNER_ONLY_SENTINEL" not in json.dumps(archive_head, ensure_ascii=False)
            assert archive_head["messages_projection"][-1][SNAPSHOT_REF]["through"] == len(ANSWER)
            with pytest.raises(LedgerIntegrityError):
                await render_answer_event(db, uuid4(), ref.thread_id, generation, spans[0])
            with pytest.raises(LedgerIntegrityError):
                await render_answer_event(db, owner, ref.thread_id, uuid4(), spans[0])
            with pytest.raises(LedgerIntegrityError):
                await render_answer_event(
                    db, owner, ref.thread_id, generation, replace(spans[0], domain_commit_id=uuid4()),
                )

        base = "/platform/v1/threads/" + ref.thread_id
        headers = {"X-User-Id": str(owner)}
        async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://testserver",
                               headers=headers) as client:
            caps = await client.get("/platform/v1/products/aidrobe/capabilities")
            assert CAPABILITY in caps.json()["capabilities"]
            assert durable.ASK_HISTORY_BINDING_CAPABILITY in caps.json()["capabilities"]
            binding_url = f"/platform/v1/aidrobe/conversations/{plugin.conversation_id}/binding"
            binding = await client.get(binding_url)
            assert binding.status_code == 200
            assert binding.json() == {
                "thread_id": ref.thread_id, "thread_generation": str(generation),
                "run_id": ref.run_id, "answer_id": str(plugin.answer_id),
            }
            assert (await client.get(binding_url, headers={"X-User-Id": str(uuid4())})).status_code == 404
            assert (await client.get(f"/platform/v1/aidrobe/conversations/{uuid4()}/binding")).status_code == 404
            page = await client.post(base + "/replay", json={"after_seq": "0"})
            assert page.status_code == 200
            assert [e["event"] for e in page.json()["events"]] == rendered
            response = await client.get(base + "/snapshot")
            assert response.status_code == 200
            assert response.json()["messages_projection"][-1]["content"] == ANSWER
            assert SNAPSHOT_REF not in response.json()["messages_projection"][-1]
            assert (await client.get(base + "/snapshot", headers={"X-User-Id": str(uuid4())})).status_code == 404
            # Rollback stops new reference writes but keeps the independent
            # reader capability for already-written canonical references.
            monkeypatch.setattr(get_settings(), "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED", False)
            caps = await client.get("/platform/v1/products/aidrobe/capabilities")
            assert READER_CAPABILITY in caps.json()["capabilities"]
            assert CAPABILITY not in caps.json()["capabilities"]
            page = await client.post(base + "/replay", json={"after_seq": "0"})
            assert [e["event"] for e in page.json()["events"]] == rendered

        # Exercise the actual HTTP producer in each binding, not only the
        # standalone renderer. The server emits standard CONTENT events and
        # the original sequence numbers, never the internal CUSTOM span.
        request = Request({"type": "http", "headers": [(b"x-user-id", str(owner).encode())]})
        for media, only_run in ((SSE, ref.run_id), (STANDARD_PROTO, ref.run_id), (SSE, None), (DURABLE_PROTO, None)):
            async with asyncio.timeout(20), aclosing(
                durable.stream(request, owner, ref.thread_id, 0, media, generation, only_run)
            ) as stream:
                chunks = [await anext(stream) for _ in frames]
            if only_run is not None:
                expected = [encode_standard(payload, media) for payload in rendered]
            else:
                expected = [
                    encode_durable(payload, thread_id=ref.thread_id, run_id=e.run_id, seq_id=e.seq_id,
                                   occurred_at_unix_ms=int(e.created_at.timestamp() * 1000), media_type=media,
                                   domain_commit_id=str(e.domain_commit_id) if e.domain_commit_id else None)
                    for e, payload in zip(frames, rendered, strict=True)
                ]
            assert chunks == expected
    finally:
        await pg.dispose()


@pytest.mark.parametrize("mode", ["cancel", "changed_answer", "erased_owner"])
async def test_canonical_answer_stops_on_cancel_source_change_or_erasure(postgres_url, monkeypatch, mode):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    plugin = SavedAnswerPlugin()
    runtime = RuntimeActivities(factory, plugin, narrative_llm=no_echo_provider)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        owner = UUID(ref.tenant_id)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        await _lose_first_span(runtime, env, ref, monkeypatch)
        async with runtime.transaction(ref) as db:
            generation = await db.scalar(text("""
                SELECT thread_generation FROM agent_threads WHERE tenant_id=:owner AND thread_id=:thread
            """), {"owner": owner, "thread": ref.thread_id})
            frames = await read_page(db, owner, ref.thread_id, 0)
            span = next(e for e in frames if is_answer_span(e.payload))
            if mode == "cancel":
                await cancel(db, owner, ref.run_id)
            elif mode == "changed_answer":
                await db.execute(
                    text("UPDATE ask_sessions SET answer='changed' WHERE id=:id"),
                    {"id": plugin.answer_id},
                )
                await db.execute(
                    text("UPDATE ask_messages SET content='changed' WHERE ask_session_id=:id"),
                    {"id": plugin.answer_id},
                )
            else:
                await erase_durable_data(db, owner)
        if mode == "cancel":
            assert await env.run(runtime.narrate, ref) == "cancelled"
            assert await env.run(runtime.settle, ref, "cancelled") == "cancelled"
            async with runtime.transaction(ref) as db:
                snap = await materialize_snapshot(db, owner, ref.thread_id)
                visible = await render_snapshot_messages(
                    db, owner, ref.thread_id, generation, snap["messages_projection"],
                )
                assert visible[-1]["content"] == ANSWER[:SPAN_CHARS * SPAN_BATCH_COUNT]
                assert not snap["recovery_projection"]["runs"][ref.run_id]["openMessages"]
        else:
            assert await env.run(runtime.narrate, ref) == (
                "checkpoint_corrupt" if mode == "changed_answer" else "retired"
            )
            async with factory.begin() as db:
                with pytest.raises(LedgerIntegrityError):
                    await render_answer_event(db, owner, ref.thread_id, generation, span)
        assert plugin.invocations == 1
    finally:
        await pg.dispose()
