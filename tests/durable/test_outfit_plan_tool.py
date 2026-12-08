import asyncio
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.plugin import DomainRejected
from app.application.outfits.plan import CreateOutfitPlan
from app.application.outfits.wear import WearOutfit
from app.config.settings import get_settings
from app.infrastructure.durable.outfit_plan_tool import PLAN_SCOPE, PLAN_TOOL, OutfitPlanProvider, outfit_plan_gateway
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.durable.tool_gateway import EffectIdentity
from app.infrastructure.persistence.models.recommendation import Outfit
from app.infrastructure.persistence.models.user import User
from app.infrastructure.persistence.repositories.recommendation_repo import SqlAlchemyRecommendationRepository
from tests.durable.test_runtime_effects import CountingPlugin, _admit


@pytest.fixture
async def plan_context(postgres_url, monkeypatch):
    monkeypatch.setattr(get_settings(), "ENABLE_OUTFIT_CALENDAR", True)
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    try:
        ref = await _admit(factory)
        assert await ActivityEnvironment().run(RuntimeActivities(factory, CountingPlugin()).prepare, ref) == "ready"
        yield factory, ref
    finally:
        await pg.dispose()


async def add_outfit(factory, owner):
    async with factory.begin() as db:
        if await db.get(User, owner) is None:
            db.add(User(id=owner))
            await db.flush()
        outfit = Outfit(
            user_id=owner, outfit_type="daily", title="Fixture", reason_text="Fixture", rank_order=1,
            score_total=1, created_at=datetime.now(UTC),
        )
        db.add(outfit)
        await db.flush()
        return outfit.id


def gateway(factory):
    return outfit_plan_gateway(factory, lambda run: frozenset({PLAN_SCOPE}))


async def test_existing_absent_scope_disabled_and_foreign_plans_cannot_be_changed(plan_context, monkeypatch):
    factory, ref = plan_context
    owner = UUID(ref.tenant_id)
    outfit = await add_outfit(factory, owner)
    planned = date(2026, 12, 8)
    args = {"outfit_id": str(outfit), "planned_date": planned.isoformat()}
    denied = outfit_plan_gateway(factory, lambda run: frozenset())
    with pytest.raises(DomainRejected, match="tool_permission_denied"):
        await denied.invoke(ref, PLAN_TOOL, args, call_id="x", key="x")
    local = gateway(factory)
    monkeypatch.setattr(get_settings(), "ENABLE_OUTFIT_CALENDAR", False)
    with pytest.raises(DomainRejected, match="tool_permission_denied"):
        await local.invoke(ref, PLAN_TOOL, args, call_id="x", key="x")
    monkeypatch.setattr(get_settings(), "ENABLE_OUTFIT_CALENDAR", True)
    foreign = await add_outfit(factory, uuid4())
    assert await local.invoke(ref, PLAN_TOOL, dict(args, outfit_id=str(foreign)), call_id="y", key="y") == "failed"
    async with factory.begin() as db:
        existing = await CreateOutfitPlan(SqlAlchemyRecommendationRepository(db)).execute(owner, outfit, planned)
    assert await local.invoke(ref, PLAN_TOOL, args, call_id="x", key="x") == "failed"
    with pytest.raises(DomainRejected, match="effect_not_confirmed"):
        await local.invoke(ref, PLAN_TOOL, args, call_id="x", key="x", undo=True)
    async with factory.begin() as db:
        assert await db.scalar(text("SELECT status FROM outfit_plan WHERE id=:p"), {"p": existing.id}) == "planned"
        rejected = list((await db.execute(text("""
            SELECT rejected,plan_id FROM agent_outfit_plan_receipts WHERE tenant_id=:owner
        """), {"owner": owner})).all())
        assert rejected == [(True, None), (True, None)]


@pytest.mark.parametrize("later", ["untouched", "rescheduled", "reactivated", "worn"])
async def test_plan_receipt_reconciliation_concurrent_retry_and_compensation(plan_context, later):
    factory, ref = plan_context
    owner = UUID(ref.tenant_id)
    outfit = await add_outfit(factory, owner)
    planned = date(2026, 12, 8)
    arguments = {"outfit_id": str(outfit), "planned_date": planned.isoformat()}
    local = gateway(factory)

    async def invoke(*, undo=False):
        return await local.invoke(ref, PLAN_TOOL, arguments, call_id="plan", key="plan-key", undo=undo)

    # A query may see the pre-apply state. The reserved execution never admits
    # a second domain write, even when a retry races a response acknowledgement.
    assert await invoke() == "completed"
    assert await asyncio.gather(invoke(), invoke()) == ["completed", "completed"]
    with pytest.raises(DomainRejected, match="idempotency_conflict"):
        await local.invoke(ref, PLAN_TOOL, dict(arguments, planned_date="2026-12-09"), call_id="plan", key="plan-key")
    async with factory.begin() as db:
        receipt = (await db.execute(text("""
            SELECT tool_execution_id,plan_id FROM agent_outfit_plan_receipts WHERE tenant_id=:owner
        """), {"owner": owner})).one()
        effect = EffectIdentity(owner, owner, "aidrobe", receipt.tool_execution_id)
        plan_id = receipt.plan_id
        assert await db.scalar(text("""
            SELECT count(*) FROM outfit_plan WHERE user_id=:owner AND outfit_id=:outfit
        """), {"owner": owner, "outfit": outfit}) == 1
        # Lose the platform acknowledgement; a retry must recover the domain
        # receipt and result instead of invoking CreateOutfitPlan again.
        await db.execute(text("""
            UPDATE agent_tool_executions SET status='in_flight',result_ref=NULL,reconciliation_status='dispatched'
            WHERE tenant_id=:owner AND tool_execution_id=:exec
        """), {"owner": owner, "exec": effect.execution_id})
    assert await invoke() == "completed"
    provider = OutfitPlanProvider(factory)
    assert (await provider.query(effect)).result_ref == plan_id
    async with factory.begin() as db:
        repo = SqlAlchemyRecommendationRepository(db)
        if later == "worn":
            await WearOutfit(repo).execute(outfit, owner, planned)
        elif later == "rescheduled":
            await db.execute(text("""
                UPDATE outfit_plan SET planned_date=planned_date+1,updated_at=now() WHERE id=:plan
            """), {"plan": plan_id})
        elif later == "reactivated":
            await db.execute(text("UPDATE outfit_plan SET status='cancelled' WHERE id=:plan"), {"plan": plan_id})
            await db.execute(text("UPDATE outfit_plan SET status='planned' WHERE id=:plan"), {"plan": plan_id})
    expected = "compensated" if later == "untouched" else "manual_review"
    assert await invoke(undo=True) == expected
    assert await invoke(undo=True) == expected
    async with factory.begin() as db:
        result = (await db.execute(text("""
            SELECT p.status,a.compensated_at,e.status AS effect_status,e.attempt,e.reconciliation_status
            FROM agent_outfit_plan_receipts a JOIN outfit_plan p ON p.id=a.plan_id
            JOIN agent_tool_executions e USING (tenant_id,tool_execution_id)
            WHERE a.tenant_id=:owner AND a.tool_execution_id=:exec
        """), {"owner": owner, "exec": effect.execution_id})).one()
        assert result.status == ("cancelled" if later == "untouched" else "planned")
        assert (result.compensated_at is not None) == (later == "untouched")
        assert result.effect_status == expected and result.attempt == 1
        assert result.reconciliation_status == ("compensated" if later == "untouched" else "compensation_rejected")
        if later == "worn":
            assert await db.scalar(text("""
                SELECT count(*) FROM wear_history WHERE user_id=:owner AND outfit_id=:outfit AND worn_date=:day
            """), {"owner": owner, "outfit": outfit, "day": planned}) == 1


async def test_query_racing_initial_dispatch_keeps_the_original_apply_admissible(plan_context, monkeypatch):
    factory, ref = plan_context
    owner = UUID(ref.tenant_id)
    outfit = await add_outfit(factory, owner)
    args = {"outfit_id": str(outfit), "planned_date": "2026-12-08"}
    local = gateway(factory)
    provider = local.bindings[PLAN_TOOL].provider
    apply = provider.apply
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused(effect, arguments):
        entered.set()
        await release.wait()
        return await apply(effect, arguments)

    monkeypatch.setattr(provider, "apply", paused)
    running = asyncio.create_task(local.invoke(ref, PLAN_TOOL, args, call_id="p", key="p"))
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            state = await local.invoke(ref, PLAN_TOOL, args, call_id="p", key="p")
            assert state == "in_flight"
            release.set()
            assert await running == "completed"
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)
    async with factory.begin() as db:
        assert await db.scalar(text("""
            SELECT count(*) FROM outfit_plan WHERE user_id=:owner AND outfit_id=:outfit
        """), {"owner": owner, "outfit": outfit}) == 1
