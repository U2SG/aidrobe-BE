"""Exercise the production Ask DB lanes with one connection in each pool."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.plugin import AidrobePlugin, DomainCommitStatus, VerifiedDecision
from app.application.durable.runtime import RunRef
from app.application.ports.ask_process import observe_ask_process, report_ask_process
from app.application.ports.llm import LlmAnswer
from app.application.ports.llm_context import record_provider_request_started, record_provider_response_received
from app.application.users.durable_data import erase_durable_data
from app.config.settings import get_settings
from app.infrastructure.durable.control import cancel
from app.infrastructure.durable.database import AskDatabaseLanes, ask_database_lanes
from app.infrastructure.durable.ledger import read_page
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.ask_conversation import AskConversation
from tests.durable.test_runtime_effects import _admit


@asynccontextmanager
async def _small_pools(
    postgres_url: str,
) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], AskDatabaseLanes]]:
    control = create_async_engine(postgres_url, pool_size=1, max_overflow=0, pool_timeout=2)
    settings = get_settings().model_copy(update={
        "DATABASE_URL": postgres_url,
        "DURABLE_ASK_DECISION_CONNECTIONS": 1,
        "DURABLE_ASK_EVIDENCE_CONNECTIONS": 1,
        "DURABLE_ASK_DB_LOCK_TIMEOUT_MS": 1500,
    })
    try:
        async with ask_database_lanes(settings) as lanes:
            yield async_sessionmaker(control, expire_on_commit=False), lanes
    finally:
        await control.dispose()


async def test_live_journal_and_cancellation_have_capacity_while_decisions_queue(postgres_url: str):
    async with _small_pools(postgres_url) as (factory, lanes):
        first, second = await _admit(factory), await _admit(factory)
        entered, release = asyncio.Event(), asyncio.Event()
        calls: list[str] = []

        class JournaledPlugin:
            product_code = "aidrobe"

            async def decide(self, session, ref, principal_id, question, preconditions, execution_id):
                calls.append(ref.tenant_id)
                attempt = uuid4()
                await record_provider_request_started(
                    attempt, provider="qwen", model="fixture", operation="ask", client_request_id=str(attempt),
                )
                await report_ask_process("aidrobe.ask_evidence", {
                    "stage": "context_prepared", "count": 2, "preference_count": 0, "has_history": False,
                })
                if ref == first:
                    entered.set()
                    await release.wait()
                await record_provider_response_received(
                    attempt, provider_request_id=None, response_id=None, stored=False,
                    http_status=200, tokens_used=9,
                )
                answer_id = str(uuid4())
                return VerifiedDecision(
                    answer_id, [], [{"aggregate_type": "ask_session", "aggregate_id": answer_id, "revision": 1}],
                    "en", 9, uuid4(), DomainCommitStatus.CONFIRMED,
                )

        runtime = RuntimeActivities(
            factory, JournaledPlugin(), decision_factory=lanes.decision,
            evidence_factory=lanes.evidence, decision_concurrency=1,
        )
        env = ActivityEnvironment()
        tasks: list[asyncio.Task[str]] = []
        try:
            async with asyncio.timeout(15):
                assert await env.run(runtime.prepare, first) == "ready"
                tasks.append(asyncio.create_task(env.run(runtime.decide, first)))
                await entered.wait()
                # All three connections have a distinct purpose. The provider
                # is stalled, but its request intent and progress are committed.
                async with runtime.transaction(first) as db:
                    assert await db.scalar(text("""
                        SELECT status FROM agent_provider_requests WHERE tenant_id=:owner AND run_id=:run
                    """), {"owner": UUID(first.tenant_id), "run": first.run_id}) == "dispatching"
                    frames = await read_page(db, UUID(first.tenant_id), first.thread_id, 0)
                    assert any(f.payload.get("content", {}).get("stage") == "context_prepared" for f in frames)
                assert await env.run(runtime.prepare, second) == "ready"
                tasks.append(asyncio.create_task(env.run(runtime.decide, second)))
                async with runtime.transaction(second) as db:
                    assert await db.scalar(text("""
                        SELECT status FROM agent_tool_executions WHERE tenant_id=:owner AND run_id=:run
                    """), {"owner": UUID(second.tenant_id), "run": second.run_id}) == "reserved"
                assert calls == [first.tenant_id]
                # Cancellation and admission did not wait for the model or the
                # single checked-out decision connection.
                async with runtime.transaction(first) as db:
                    assert (await cancel(db, UUID(first.tenant_id), first.run_id))["status"] == "cancel_requested"
                release.set()
                assert await tasks[0] == "effect_unknown"
                assert await tasks[1] == "committed"
                assert await env.run(runtime.settle, first, "effect_unknown") == "cancelled"
                assert calls == [first.tenant_id, second.tenant_id]
                async with runtime.transaction(first) as db:
                    assert await db.scalar(text("""
                        SELECT count(*) FROM agent_domain_commits WHERE tenant_id=:owner
                    """), {"owner": UUID(first.tenant_id)}) == 0
                async with runtime.transaction(second) as db:
                    assert await db.scalar(text("""
                        SELECT status FROM agent_provider_requests WHERE tenant_id=:owner AND run_id=:run
                    """), {"owner": UUID(second.tenant_id), "run": second.run_id}) == "consumed"
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("contender", ["revision", "account_lock", "erase"])
async def test_account_and_conversation_updates_do_not_deadlock_live_ask(postgres_url, monkeypatch, contender):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_ASK_STRUCTURED_OUTPUT": False, "ENABLE_ASK_TOOLS": False,
        "ENABLE_DESIGNER_SESSIONS": False, "ENABLE_COST_GUARD": False,
        "LLM_PROVIDER": "qwen",
    }.items():
        monkeypatch.setattr(settings, key, value)

    entered, release, erasing = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Provider:
        calls = 0

        async def ask(self, system_prompt, question, *, json_mode=False):
            self.calls += 1
            entered.set()
            await release.wait()
            return LlmAnswer("Try a simple layered look.", 7)

        async def polish_reason(self, prompt):
            raise AssertionError("unexpected extra provider call")

    provider = Provider()
    async with _small_pools(postgres_url) as (factory, lanes):
        ref = await _admit(factory)
        owner, conversation = UUID(ref.tenant_id), uuid4()
        runtime = RuntimeActivities(
            factory, AidrobePlugin(lambda: provider, lambda: None),
            decision_factory=lanes.decision, evidence_factory=lanes.evidence, decision_concurrency=1,
        )
        env = ActivityEnvironment()
        async with runtime.transaction(ref) as db:
            db.add(AskConversation(id=conversation, user_id=owner, styling_revision=0, message_count=0))
            await db.flush()
            await db.execute(text("""
                INSERT INTO agent_thread_domains (tenant_id,thread_id,conversation_id)
                VALUES (:owner,:thread,:conversation)
            """), {"owner": owner, "thread": ref.thread_id, "conversation": conversation})

        async def erase() -> None:
            async with runtime.transaction(ref) as db:
                # Establish the inverse lock edge deliberately. The decision
                # holds the effect row; erasure holds User and cascades to it.
                await db.execute(text("SELECT id FROM users WHERE id=:owner FOR UPDATE NOWAIT"), {"owner": owner})
                erasing.set()
                await erase_durable_data(db, owner)

        work: list[asyncio.Task] = []
        try:
            async with asyncio.timeout(15):
                assert await env.run(runtime.prepare, ref) == "ready"
                task = asyncio.create_task(env.run(runtime.decide, ref))
                work.append(task)
                await entered.wait()
                if contender == "revision":
                    async with runtime.transaction(ref) as db:
                        await db.execute(text("SELECT id FROM users WHERE id=:owner FOR NO KEY UPDATE NOWAIT"),
                                         {"owner": owner})
                        # Old implementation held FOR UPDATE across provider I/O.
                        await db.execute(text("""
                            SELECT id FROM ask_conversations WHERE id=:id FOR UPDATE NOWAIT
                        """), {"id": conversation})
                        await db.execute(text("""
                            UPDATE ask_conversations SET styling_revision=1 WHERE id=:id
                        """), {"id": conversation})
                    release.set()
                    assert await task == "interrupted"
                elif contender == "account_lock":
                    async with runtime.transaction(ref) as db:
                        await db.execute(text("SELECT id FROM users WHERE id=:owner FOR NO KEY UPDATE NOWAIT"),
                                         {"owner": owner})
                        release.set()
                        # The writer must finish while this lock is STILL held.
                        # A timeout/retry after its release is not a passing test.
                        async with asyncio.timeout(3):
                            assert await task == "effect_unknown"
                else:
                    deletion = asyncio.create_task(erase())
                    work.append(deletion)
                    await erasing.wait()
                    release.set()
                    assert await task == "effect_unknown"
                    await deletion
                assert provider.calls == 1
                async with runtime.transaction(ref) as db:
                    assert await db.scalar(text("SELECT count(*) FROM ask_sessions WHERE user_id=:owner"),
                                           {"owner": owner}) == 0
                    if contender == "revision":
                        assert await db.scalar(text("""
                            SELECT styling_revision FROM ask_conversations WHERE id=:id
                        """), {"id": conversation}) == 1
                    if contender == "erase":
                        assert await db.scalar(text("""
                            SELECT count(*) FROM agent_runs WHERE tenant_id=:owner
                        """), {"owner": owner}) == 0
        finally:
            release.set()
            for task in work:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*work, return_exceptions=True)


async def test_optional_observer_does_not_repeat_failed_database_waits():
    calls = 0

    async def unavailable(kind, content):
        nonlocal calls
        calls += 1
        raise TimeoutError("contended")

    with observe_ask_process(unavailable):
        for _ in range(12):
            await report_ask_process("aidrobe.ask_evidence", {})
    assert calls == 1
