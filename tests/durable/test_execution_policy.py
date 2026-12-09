"""Durable Ask route and budget snapshots cannot change on retry."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.durable.execution_policy import AskExecutionPolicy
from app.application.durable.plugin import digest
from app.config.settings import Settings
from app.infrastructure.durable.ledger import set_tenant
from app.infrastructure.durable.runtime_effects import pin_ask_execution_policy, reserve_ask_execution
from tests.durable.test_runtime_effects import _admit


async def test_ask_execution_policy_is_pinned_to_reserved_effect(postgres_url: str) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ref = await _admit(factory)
    owner = UUID(ref.tenant_id)
    question = "明天旅行参加婚礼，保留锁定上衣，同时兼顾天气和舒适度。"
    first_settings = Settings(
        LLM_PROVIDER="qwen", LLM_ROUTING_MODE="quality_first",
        QWEN_API_KEY="qwen-test", OPENAI_API_KEY="openai-test",
    )
    changed_settings = Settings(
        LLM_PROVIDER="qwen", LLM_ROUTING_MODE="static",
        QWEN_API_KEY="qwen-test", OPENAI_API_KEY="openai-test",
    )
    try:
        async with factory.begin() as session:
            await set_tenant(session, owner)
            run = (await session.execute(text("""
                SELECT r.*,t.product_code,t.owner_id,u.deactivated_at,u.purged_at
                FROM agent_runs r
                JOIN agent_threads t ON (r.tenant_id,r.thread_id)=(t.tenant_id,t.thread_id)
                JOIN users u ON r.principal_id=u.id AND t.owner_id=u.id
                WHERE r.tenant_id=:tenant AND r.thread_id=:thread AND r.run_id=:run
            """), {"tenant": owner, "thread": ref.thread_id, "run": ref.run_id})).mappings().one()
            effect = await reserve_ask_execution(
                session, run, question=question, key=ref.workflow_id,
                args_hash=digest([str(owner), question, []]),
            )
            first = await pin_ask_execution_policy(
                session, owner, effect["tool_execution_id"], question, [], first_settings,
            )
        assert isinstance(first, AskExecutionPolicy)
        assert first.provider == "openai"
        async with factory.begin() as session:
            await set_tenant(session, owner)
            second = await pin_ask_execution_policy(
                session, owner, effect["tool_execution_id"], question, [], changed_settings,
            )
            stored = await session.scalar(text("""
                SELECT execution_policy FROM agent_tool_executions
                WHERE tenant_id=:tenant AND tool_execution_id=:execution
            """), {"tenant": owner, "execution": effect["tool_execution_id"]})
        assert second == first
        assert stored["provider"] == "openai"
        assert stored["model"] == first.model
        assert stored["route_mode"] == "quality_first"
    finally:
        await engine.dispose()
