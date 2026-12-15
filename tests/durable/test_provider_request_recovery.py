import asyncio
import hashlib
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.ask.task_plan import DesignerTaskPlan
from app.application.durable.ask_process import EVIDENCE_ACTIVITY, PLAN_ACTIVITY, public_plan_content
from app.application.durable.plugin import AidrobePlugin, DomainCommitStatus, VerifiedDecision, digest
from app.application.durable.runtime import RunRef
from app.application.ports.ask_process import report_ask_process
from app.application.ports.llm import LlmAnswer
from app.application.ports.llm_context import (
    AskExecutionPolicy,
    ToolReplayUnsafe,
    complete_provider_tool_round,
    current_ask_execution_policy,
    load_designer_task_plan,
    load_provider_tool_rounds,
    provider_request_recording,
    record_designer_task_plan,
    record_provider_request_failed,
    record_provider_request_started,
    record_provider_response_received,
    record_provider_tool_receipt,
)
from app.application.users.durable_data import erase_durable_data
from app.config.settings import Settings, get_settings
from app.infrastructure.durable.ledger import read_page
from app.infrastructure.durable.provider_request_ledger import DurableProviderRequestRecorder
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.durable.runtime_effects import pin_ask_execution_policy, reserve_ask_execution
from app.infrastructure.durable.runtime_nodes import read_ask_node, transition_ask_node
from app.infrastructure.llm import openai_llm
from app.infrastructure.llm.request_context import provider_request_identity
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from tests.durable.test_runtime_effects import _admit


class CrashAfterStoredResponsePlugin:
    product_code = "aidrobe"

    def __init__(self) -> None:
        self.provider_calls = 0
        self.recovery_calls = 0

    async def decide(
        self, session, ref: RunRef, principal_id: UUID, question: str,
        preconditions: list[dict], execution_id: UUID,
    ) -> VerifiedDecision:
        self.provider_calls += 1
        identity = provider_request_identity("openai", "https://api.openai.com/v1/responses")
        await record_provider_request_started(
            identity.request_attempt_id, provider="openai", model="gpt-5.2",
            operation="ask", client_request_id=identity.client_request_id,
        )
        await record_provider_response_received(
            identity.request_attempt_id, provider_request_id="provider-req-123",
            response_id="resp_durable_123", response_model="gpt-5.2-2026-12-01",
            stored=True, http_status=200, tokens_used=19,
        )
        # Simulate the process/transaction dying after the provider response is
        # durably journaled but before the domain decision can commit.
        raise RuntimeError("simulated crash after provider response receipt")

    async def decide_from_recovered_response(
        self, session, ref: RunRef, principal_id: UUID, question: str,
        preconditions: list[dict], execution_id: UUID, answer: LlmAnswer,
    ) -> VerifiedDecision:
        self.recovery_calls += 1
        if self.recovery_calls == 1:
            raise RuntimeError("simulated crash after response retrieval")
        assert answer.text == '{"answer":"recovered"}'
        assert answer.tokens_used == 19
        answer_id = str(uuid4())
        return VerifiedDecision(
            answer_id, [str(uuid4())],
            [{"aggregate_type": "ask_session", "aggregate_id": answer_id, "revision": 1}],
            "en", answer.tokens_used, uuid4(), DomainCommitStatus.CONFIRMED,
        )


async def test_stored_openai_response_is_retrieved_after_domain_transaction_crash(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    plugin = CrashAfterStoredResponsePlugin()
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)

    retrieval_calls = 0

    async def retrieve(self, response_id: str, *, expected_model: str | None = None) -> LlmAnswer:
        nonlocal retrieval_calls
        retrieval_calls += 1
        assert response_id == "resp_durable_123"
        assert expected_model == "gpt-5.2-2026-12-01"
        return LlmAnswer('{"answer":"recovered"}', 19)

    monkeypatch.setattr(openai_llm.OpenAiLlm, "retrieve_response", retrieve)
    try:
        assert await activity_env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(RuntimeError, match="simulated crash"):
            await activity_env.run(runtime.decide, ref)
        assert plugin.provider_calls == 1
        assert plugin.recovery_calls == 0

        async with runtime.transaction(ref) as session:
            before = (await session.execute(text("""
                SELECT status,response_id,response_model,stored FROM agent_provider_requests
                WHERE tenant_id=:tenant
            """), {"tenant": UUID(ref.tenant_id)})).mappings().one()
            effect_before = await session.scalar(text("""
                SELECT status FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})
        assert dict(before) == {
            "status": "response_received", "response_id": "resp_durable_123",
            "response_model": "gpt-5.2-2026-12-01", "stored": True,
        }
        assert effect_before == "in_flight"

        with pytest.raises(RuntimeError, match="simulated crash after response retrieval"):
            await activity_env.run(runtime.decide, ref)
        assert retrieval_calls == 1
        assert plugin.provider_calls == 1
        assert plugin.recovery_calls == 1
        async with runtime.transaction(ref) as session:
            retrieved_status = await session.scalar(text("""
                SELECT status FROM agent_provider_requests WHERE tenant_id=:tenant
            """), {"tenant": UUID(ref.tenant_id)})
        assert retrieved_status == "retrieved"

        assert await activity_env.run(runtime.decide, ref) == "committed"
        assert retrieval_calls == 2
        assert plugin.provider_calls == 1
        assert plugin.recovery_calls == 2

        async with runtime.transaction(ref) as session:
            recovered = (await session.execute(text("""
                SELECT status,response_id,retrieved_at FROM agent_provider_requests
                WHERE tenant_id=:tenant
            """), {"tenant": UUID(ref.tenant_id)})).mappings().one()
            effect_after = await session.scalar(text("""
                SELECT status FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})
        assert recovered["status"] == "consumed"
        assert recovered["response_id"] == "resp_durable_123"
        assert recovered["retrieved_at"] is not None
        assert effect_after == "completed"
        assert await activity_env.run(runtime.narrate, ref) == "committed"
        assert await activity_env.run(runtime.settle, ref, "committed") == "completed"
    finally:
        await engine.dispose()


async def test_real_aidrobe_plugin_reuses_retrieved_response_and_revalidates_domain(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "ENABLE_ASK_AIDROBE", True)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "ENABLE_ASK_STRUCTURED_OUTPUT", True)
    monkeypatch.setattr(settings, "ENABLE_ASK_TOOLS", False)

    class ProviderThatLosesItsAcknowledgement:
        calls = 0

        async def ask(self, system_prompt: str, question: str, *, json_mode: bool = False) -> LlmAnswer:
            self.calls += 1
            assert json_mode
            identity = provider_request_identity("openai", "https://api.openai.com/v1/responses")
            await record_provider_request_started(
                identity.request_attempt_id, provider="openai", model="gpt-5.2",
                operation="ask", client_request_id=identity.client_request_id,
            )
            await record_provider_response_received(
                identity.request_attempt_id, provider_request_id="provider-req-real-plugin",
                response_id="resp_real_plugin", response_model="gpt-5.2-2026-12-01",
                stored=True, http_status=200, tokens_used=23,
            )
            raise RuntimeError("simulated worker loss after provider response receipt")

        async def polish_reason(self, prompt: str) -> str:
            return ""

    provider = ProviderThatLosesItsAcknowledgement()
    plugin = AidrobePlugin(lambda: provider, lambda: None)
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)
    item_id = uuid4()

    async def retrieve(
        self, response_id: str, *, expected_model: str | None = None,
    ) -> LlmAnswer:
        assert response_id == "resp_real_plugin"
        assert expected_model == "gpt-5.2-2026-12-01"
        return LlmAnswer(
            '{"answer":"Wear the verified blue top.","referenced_items":[1]}', 23,
        )

    monkeypatch.setattr(openai_llm.OpenAiLlm, "retrieve_response", retrieve)
    try:
        async with factory.begin() as session:
            session.add(WardrobeItem(
                id=item_id, user_id=UUID(ref.tenant_id), title="Verified blue top",
                category="top", color_main="blue",
            ))

        assert await activity_env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(RuntimeError, match="simulated worker loss"):
            await activity_env.run(runtime.decide, ref)
        assert provider.calls == 1

        assert await activity_env.run(runtime.decide, ref) == "committed"
        assert provider.calls == 1

        async with runtime.transaction(ref) as session:
            saved = (await session.execute(text("""
                SELECT answer,item_refs FROM ask_sessions WHERE user_id=:owner
            """), {"owner": UUID(ref.tenant_id)})).mappings().one()
            committed = await session.scalar(text("""
                SELECT status FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})
            request_status = await session.scalar(text("""
                SELECT status FROM agent_provider_requests
                WHERE tenant_id=:tenant AND tool_execution_id=(
                    SELECT tool_execution_id FROM agent_tool_executions
                    WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
                )
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})

        assert saved["answer"] == "Wear the verified blue top."
        assert saved["item_refs"] == [str(item_id)]
        assert committed == "completed"
        assert request_status == "consumed"
        # A lost Temporal Activity acknowledgement after the domain commit
        # must read the completed effect, not retrieve or regenerate again.
        assert await activity_env.run(runtime.decide, ref) == "committed"
        assert provider.calls == 1
        assert await activity_env.run(runtime.narrate, ref) == "committed"
        assert await activity_env.run(runtime.settle, ref, "committed") == "completed"

        # Account erasure removes the run and cascades its provider request ledger.
        async with factory.begin() as session:
            await erase_durable_data(session, UUID(ref.tenant_id))
        async with factory() as session:
            remaining_requests = await session.scalar(text("""
                SELECT count(*) FROM agent_provider_requests WHERE tenant_id=:tenant
            """), {"tenant": UUID(ref.tenant_id)})
        assert remaining_requests == 0
    finally:
        await engine.dispose()


async def test_qwen_response_without_retrieval_capability_is_never_regenerated(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "ENABLE_ASK_AIDROBE", True)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "qwen")
    monkeypatch.setattr(settings, "ENABLE_ASK_STRUCTURED_OUTPUT", True)
    monkeypatch.setattr(settings, "ENABLE_ASK_TOOLS", False)

    class QwenProviderThatLosesItsAcknowledgement:
        calls = 0

        async def ask(self, system_prompt: str, question: str, *, json_mode: bool = False) -> LlmAnswer:
            self.calls += 1
            identity = provider_request_identity(
                "qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            )
            await record_provider_request_started(
                identity.request_attempt_id, provider="qwen", model="qwen-test",
                operation="ask", client_request_id=None,
            )
            await record_provider_response_received(
                identity.request_attempt_id, provider_request_id="qwen-request-1",
                response_id=None, stored=False, http_status=200, tokens_used=9,
            )
            raise RuntimeError("simulated worker loss after Qwen response")

        async def polish_reason(self, prompt: str) -> str:
            return ""

    provider = QwenProviderThatLosesItsAcknowledgement()
    plugin = AidrobePlugin(lambda: provider, lambda: None)
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)
    try:
        assert await activity_env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(RuntimeError, match="simulated worker loss"):
            await activity_env.run(runtime.decide, ref)
        assert provider.calls == 1

        assert await activity_env.run(runtime.decide, ref) == "effect_unknown"
        assert provider.calls == 1

        async with runtime.transaction(ref) as session:
            request_status = await session.scalar(text("""
                SELECT status FROM agent_provider_requests
                WHERE tenant_id=:tenant AND tool_execution_id=(
                    SELECT tool_execution_id FROM agent_tool_executions
                    WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
                )
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})
        assert request_status == "unavailable"
        assert await activity_env.run(runtime.settle, ref, "effect_unknown") == "failed"
        async with runtime.transaction(ref) as session:
            reconciliation = await session.scalar(text("""
                SELECT reconciliation_status FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})
        assert reconciliation == "unknown"
    finally:
        await engine.dispose()


async def test_qwen_dispatch_without_response_receipt_is_not_replayed(postgres_url: str) -> None:
    class QwenDispatchLostPlugin:
        product_code = "aidrobe"

        def __init__(self) -> None:
            self.provider_calls = 0

        async def decide(
            self, session: AsyncSession, ref: RunRef, principal_id: UUID, question: str,
            preconditions: list[dict[str, Any]], execution_id: UUID,
        ) -> VerifiedDecision:
            self.provider_calls += 1
            identity = provider_request_identity(
                "qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            )
            await record_provider_request_started(
                identity.request_attempt_id, provider="qwen", model="qwen-test",
                operation="ask", client_request_id=None,
            )
            await record_provider_request_failed(identity.request_attempt_id, error_type="ReadTimeout")
            raise RuntimeError("simulated worker loss after Qwen dispatch without response")

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    plugin = QwenDispatchLostPlugin()
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)
    try:
        assert await activity_env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(RuntimeError, match="after Qwen dispatch without response"):
            await activity_env.run(runtime.decide, ref)
        assert plugin.provider_calls == 1

        async with runtime.transaction(ref) as session:
            request = (await session.execute(text("""
                SELECT status,error_type,response_id,stored FROM agent_provider_requests
                WHERE tenant_id=:tenant AND tool_execution_id=(
                    SELECT tool_execution_id FROM agent_tool_executions
                    WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
                )
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).mappings().one()
            effect = (await session.execute(text("""
                SELECT status,reconciliation_status FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).mappings().one()

        assert dict(request) == {
            "status": "failed", "error_type": "ReadTimeout", "response_id": None, "stored": False,
        }
        assert dict(effect) == {"status": "in_flight", "reconciliation_status": None}

        assert await activity_env.run(runtime.decide, ref) == "effect_unknown"
        assert plugin.provider_calls == 1
        assert await activity_env.run(runtime.settle, ref, "effect_unknown") == "failed"

        async with runtime.transaction(ref) as session:
            final_effect = (await session.execute(text("""
                SELECT status,reconciliation_status,last_error FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).mappings().one()
        assert dict(final_effect) == {
            "status": "manual_review", "reconciliation_status": "unknown",
            "last_error": "effect_unknown",
        }
        assert plugin.provider_calls == 1
    finally:
        await engine.dispose()


async def test_expired_openai_response_is_manual_review_without_regeneration(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.application.ports.llm import ProviderResponseUnavailable

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    plugin = CrashAfterStoredResponsePlugin()
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)
    retrieval_calls = 0

    async def retrieve(
        self, response_id: str, *, expected_model: str | None = None,
    ) -> LlmAnswer:
        nonlocal retrieval_calls
        retrieval_calls += 1
        assert response_id == "resp_durable_123"
        assert expected_model == "gpt-5.2-2026-12-01"
        raise ProviderResponseUnavailable("http_404")

    monkeypatch.setattr(openai_llm.OpenAiLlm, "retrieve_response", retrieve)
    try:
        assert await activity_env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(RuntimeError, match="simulated crash after provider response receipt"):
            await activity_env.run(runtime.decide, ref)
        assert plugin.provider_calls == 1

        assert await activity_env.run(runtime.decide, ref) == "effect_unknown"
        assert retrieval_calls == 1
        assert plugin.provider_calls == 1
        assert plugin.recovery_calls == 0

        async with runtime.transaction(ref) as session:
            request = (await session.execute(text("""
                SELECT status,error_type,response_id,stored FROM agent_provider_requests
                WHERE tenant_id=:tenant AND tool_execution_id=(
                    SELECT tool_execution_id FROM agent_tool_executions
                    WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
                )
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).mappings().one()
        assert dict(request) == {
            "status": "unavailable", "error_type": "ProviderResponseUnavailable",
            "response_id": "resp_durable_123", "stored": True,
        }

        assert await activity_env.run(runtime.settle, ref, "effect_unknown") == "failed"
        async with runtime.transaction(ref) as session:
            effect = (await session.execute(text("""
                SELECT status,reconciliation_status,last_error FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).mappings().one()
        assert dict(effect) == {
            "status": "manual_review", "reconciliation_status": "unknown",
            "last_error": "effect_unknown",
        }
        assert retrieval_calls == 1
        assert plugin.provider_calls == 1
    finally:
        await engine.dispose()


async def test_concurrent_duplicate_activity_waits_for_original_decision(
    postgres_url: str,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowPlugin:
        product_code = "aidrobe"

        def __init__(self) -> None:
            self.calls = 0

        async def decide(
            self, session, ref: RunRef, principal_id: UUID, question: str,
            preconditions: list[dict], execution_id: UUID,
        ) -> VerifiedDecision:
            self.calls += 1
            entered.set()
            await release.wait()
            answer_id = str(uuid4())
            return VerifiedDecision(
                answer_id, [],
                [{"aggregate_type": "ask_session", "aggregate_id": answer_id, "revision": 1}],
                "en", 7, uuid4(), DomainCommitStatus.CONFIRMED,
            )

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    plugin = SlowPlugin()
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)
    first = second = None
    try:
        assert await activity_env.run(runtime.prepare, ref) == "ready"
        first = asyncio.create_task(activity_env.run(runtime.decide, ref))
        async with asyncio.timeout(10):
            await entered.wait()
        second = asyncio.create_task(activity_env.run(runtime.decide, ref))
        # Let the duplicate reach the effect-row lock while the original
        # decision is still executing inside its transaction.
        await asyncio.sleep(0.05)
        release.set()
        results = list(await asyncio.gather(first, second))
        assert results == ["committed", "committed"]
        assert plugin.calls == 1
    finally:
        release.set()
        pending = [task for task in (first, second) if task is not None]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await engine.dispose()


async def test_tool_round_receipt_cannot_be_replayed_as_single_ask(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CrashAfterToolThenAsk(CrashAfterStoredResponsePlugin):
        async def decide(
            self, session: AsyncSession, ref: RunRef, principal_id: UUID, question: str,
            preconditions: list[dict[str, Any]], execution_id: UUID,
        ) -> VerifiedDecision:
            identity = provider_request_identity("openai", "https://api.openai.com/v1/responses")
            await record_provider_request_started(
                identity.request_attempt_id, provider="openai", model="gpt-5.2",
                operation="tool_round", client_request_id=identity.client_request_id,
            )
            await record_provider_response_received(
                identity.request_attempt_id, provider_request_id="tool-round-req",
                response_id="resp_tool_round", response_model="gpt-5.2",
                stored=True, http_status=200, tokens_used=10,
            )
            return await super().decide(session, ref, principal_id, question, preconditions, execution_id)

    async def retrieve(
        self, response_id: str, *, expected_model: str | None = None,
    ) -> LlmAnswer:
        raise AssertionError("A final text response cannot replay earlier local tools")

    monkeypatch.setattr(openai_llm.OpenAiLlm, "retrieve_response", retrieve)
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    plugin = CrashAfterToolThenAsk()
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)
    try:
        assert await activity_env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(RuntimeError, match="simulated crash"):
            await activity_env.run(runtime.decide, ref)
        assert await activity_env.run(runtime.decide, ref) == "effect_unknown"
        assert await activity_env.run(runtime.settle, ref, "effect_unknown") == "failed"
        assert plugin.provider_calls == 1 and plugin.recovery_calls == 0
    finally:
        await engine.dispose()


async def test_durable_activity_reenters_pinned_provider_for_complete_tool_rounds(
    postgres_url: str,
) -> None:
    class RecoveringToolRoundPlugin:
        product_code = "aidrobe"

        def __init__(self) -> None:
            self.policy: AskExecutionPolicy | None = None
            self.rounds: list[dict[str, Any]] = []
            self.expected_plan: dict[str, Any] = {}
            self.reloaded_plan: dict[str, Any] | None = None
            self.plan_was_missing_before_pin = False
            self.conflicting_plan_rejected = False

        async def decide(
            self, session: AsyncSession, ref: RunRef, principal_id: UUID, question: str,
            preconditions: list[dict[str, Any]], execution_id: UUID,
        ) -> VerifiedDecision:
            self.policy = current_ask_execution_policy()
            self.rounds = await load_provider_tool_rounds()
            assert self.policy is not None
            assert self.rounds and self.rounds[0]["round_status"] == "tools_completed"
            self.reloaded_plan = await load_designer_task_plan()
            self.plan_was_missing_before_pin = self.reloaded_plan is None
            assert self.plan_was_missing_before_pin
            await record_designer_task_plan(self.expected_plan)
            await report_ask_process(PLAN_ACTIVITY, public_plan_content(
                DesignerTaskPlan.model_validate(self.expected_plan), committed=False,
            ))
            fact = {"stage": "wardrobe_search", "count": 3, "filters": ["category"], "category": "top"}
            await report_ask_process(EVIDENCE_ACTIVITY, fact)
            await report_ask_process(EVIDENCE_ACTIVITY, fact)
            await report_ask_process(EVIDENCE_ACTIVITY, {**fact, "category": "shoes", "count": 1})
            # Independent public ledger transaction must be visible before
            # the enclosing business decision can commit.
            async with factory.begin() as evidence_session:
                live_frames = await read_page(evidence_session, principal_id, ref.thread_id, 0)
            evidence = [f.payload for f in live_frames if f.payload.get("activityType") == EVIDENCE_ACTIVITY]
            assert len(evidence) == 2
            assert [f["content"]["category"] for f in evidence] == ["top", "shoes"]
            assert len({f["messageId"] for f in evidence}) == 2
            assert any(
                f.payload.get("content", {}).get("stage") == "scope_planned" for f in live_frames
            )
            self.reloaded_plan = await load_designer_task_plan()
            assert self.reloaded_plan == self.expected_plan
            conflicting_plan = {**self.expected_plan, "target_slots": ["shoes", "top"]}
            try:
                await record_designer_task_plan(conflicting_plan)
            except ToolReplayUnsafe:
                self.conflicting_plan_rejected = True
            answer_id = str(uuid4())
            return VerifiedDecision(
                answer_id, [str(uuid4())],
                [{"aggregate_type": "ask_session", "aggregate_id": answer_id, "revision": 1}],
                "en", 11, uuid4(), DomainCommitStatus.CONFIRMED,
            )

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    plugin = RecoveringToolRoundPlugin()
    runtime = RuntimeActivities(factory, plugin)
    activity_env = ActivityEnvironment()
    ref = await _admit(factory)
    pinned_plan: dict[str, Any] = {}
    try:
        assert await activity_env.run(runtime.prepare, ref) == "ready"
        async with runtime.transaction(ref) as session:
            run = (await session.execute(text("""
                SELECT r.*,t.product_code,t.owner_id,u.deactivated_at,u.purged_at
                FROM agent_runs r
                JOIN agent_threads t ON (r.tenant_id,r.thread_id)=(t.tenant_id,t.thread_id)
                JOIN users u ON r.principal_id=u.id AND t.owner_id=u.id
                WHERE r.tenant_id=:tenant AND r.thread_id=:thread AND r.run_id=:run
            """), {
                "tenant": UUID(ref.tenant_id), "thread": ref.thread_id, "run": ref.run_id,
            })).mappings().one()
            question, preconditions, materials, scope = await runtime._inputs(session, run, ref)
            assert scope.command is None
            assert materials == ()
            effect = await reserve_ask_execution(
                session, run, question=question, key=ref.workflow_id,
                args_hash=digest([str(run["principal_id"]), question, preconditions]),
            )
            policy = await pin_ask_execution_policy(
                session, run["tenant_id"], effect["tool_execution_id"], question, preconditions,
                Settings(
                    LLM_PROVIDER="qwen", LLM_ROUTING_MODE="static", QWEN_API_KEY="qwen-test",
                    OPENAI_API_KEY="openai-test",
                ),
            )
            assert policy is not None and policy.provider == "qwen"
            pinned_plan = {
                "version": 1,
                "execution_id": str(effect["tool_execution_id"]),
                "request_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest(),
                "mode": "local_adjustment",
                "target_slots": ["shoes"],
                "source_item_ids": [],
                "source_item_categories": {},
                "change_item_ids": [],
                "preserved_item_ids": [],
                "flexible_item_ids": [],
                "required_target_slots": ["shoes"],
                "locked_item_ids": [],
                "locked_item_categories": {},
                "excluded_item_ids": [],
                "minimum_replacement_count": 0,
                "verification_required": True,
                "budget": {
                    "provider": policy.provider,
                    "model": policy.model,
                    "route_mode": policy.route_mode,
                    "route_reason": policy.route_reason,
                    "complexity_score": policy.complexity_score,
                    "policy_version": policy.policy_version,
                    "max_rounds": policy.max_rounds,
                    "max_total_tokens": policy.max_total_tokens,
                    "max_output_tokens_per_round": policy.max_output_tokens_per_round,
                    "timeout_seconds": policy.timeout_seconds,
                },
            }
            plugin.expected_plan = pinned_plan
            node = await read_ask_node(session, ref)
            assert node is not None and node.status == "scheduled"
            await transition_ask_node(session, ref, node, "running", attempt=1)
            await session.execute(text("""
                UPDATE agent_tool_executions SET status='in_flight',attempt=1,started_at=now()
                WHERE tenant_id=:tenant AND tool_execution_id=:execution
            """), {"tenant": UUID(ref.tenant_id), "execution": effect["tool_execution_id"]})
            attempt_id = uuid4()
            assistant = {
                "role": "assistant",
                "content": "",
                "offered_tools": ["search_wardrobe"],
                "tool_calls": [{
                    "id": "call-search-1", "type": "function",
                    "function": {"name": "search_wardrobe", "arguments": '{"category":"shoes"}'},
                }],
            }
        recorder = DurableProviderRequestRecorder(factory, ref, effect["tool_execution_id"])
        with provider_request_recording(recorder):
            await record_provider_request_started(
                attempt_id, provider="qwen", model=policy.model, operation="tool_round",
                client_request_id="test-request",
            )
            await record_provider_response_received(
                attempt_id, provider_request_id="test-provider-request", response_id=None,
                stored=False, http_status=200, tokens_used=10,
                round_number=1, assistant_message=assistant, round_status="tool_calls_pending",
                prompt_tokens=7, completion_tokens=3,
            )
            await record_provider_tool_receipt(
                attempt_id, call_id="call-search-1",
                receipt={
                    "tool": "search_wardrobe", "status": "completed",
                    "replay_policy": "reexecute", "result_sha256": "a" * 64,
                },
            )
            await complete_provider_tool_round(attempt_id)

        assert await activity_env.run(runtime.decide, ref) == "committed"
        assert plugin.policy == policy
        assert plugin.plan_was_missing_before_pin is True
        assert plugin.reloaded_plan == pinned_plan
        assert plugin.conflicting_plan_rejected is True
        assert len(plugin.rounds) == 1
        assert plugin.rounds[0]["round_number"] == 1
        assert plugin.rounds[0]["assistant_message"]["tool_calls"][0]["id"] == "call-search-1"
        async with runtime.transaction(ref) as session:
            status = await session.scalar(text("""
                SELECT status FROM agent_provider_requests
                WHERE tenant_id=:tenant AND request_attempt_id=:attempt
            """), {"tenant": UUID(ref.tenant_id), "attempt": attempt_id})
            stored_plan = await session.scalar(text("""
                SELECT design_plan FROM agent_designer_task_plans
                WHERE tenant_id=:tenant AND run_id=:run AND tool_execution_id=:execution
            """), {
                "tenant": UUID(ref.tenant_id), "run": ref.run_id,
                "execution": effect["tool_execution_id"],
            })
            frames = await read_page(session, UUID(ref.tenant_id), ref.thread_id, 0)
        public_scope = [f.payload for f in frames if f.payload.get("activityType") == "aidrobe.ask_plan"]
        assert [event["content"]["stage"] for event in public_scope] == ["scope_planned", "scope_committed"]
        assert public_scope[1]["content"] == {
            "stage": "scope_committed", "mode": "local_adjustment", "target_slots": ["shoes"],
            "preserved_slots": [], "locked_slots": [],
        }
        assert status == "consumed"
        assert stored_plan["mode"] == "local_adjustment"
        assert stored_plan["target_slots"] == ["shoes"]
        assert stored_plan["execution_id"] == str(effect["tool_execution_id"])
        assert stored_plan["budget"]["provider"] == "qwen"
    finally:
        await engine.dispose()
