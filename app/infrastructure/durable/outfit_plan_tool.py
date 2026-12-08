"""Internal Tool OS binding for creating and conditionally undoing an Aidrobe calendar plan."""

from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.durable.plugin import DomainRejected, digest
from app.application.durable.tool_catalog import ToolCatalog
from app.application.outfits.plan import CreateOutfitPlan
from app.config.settings import get_settings
from app.infrastructure.durable.ledger import set_tenant
from app.infrastructure.durable.tool_gateway import EffectIdentity, ProviderEvidence, ToolBinding, ToolGateway
from app.infrastructure.persistence.repositories.recommendation_repo import SqlAlchemyRecommendationRepository

PLAN_TOOL = "aidrobe.calendar.create_plan"
PLAN_SCOPE = "outfit_plans:write"
PLAN_MANIFEST = {
    "product_code": "aidrobe", "name": PLAN_TOOL, "version": "1", "execution_target": "server",
    "description": "Create a new calendar plan for an outfit owned by the authenticated user.",
    "input_schema": {
        "type": "object", "additionalProperties": False, "required": ["outfit_id", "planned_date"],
        "properties": {"outfit_id": {"type": "string", "format": "uuid"},
                       "planned_date": {"type": "string", "format": "date"}},
    },
    "output_schema": {
        "type": "object", "additionalProperties": False, "required": ["plan_id"],
        "properties": {"plan_id": {"type": "string", "format": "uuid"}},
    },
    "permission_scopes": [PLAN_SCOPE], "side_effect_class": "write_reversible",
    "idempotency_policy": "required", "timeout_ms": 10000,
    "retry_policy": {"max_attempts": 2, "strategy": "query_before_retry"},
    "data_classification": "personal", "audit_policy": "original_plan_version_and_result_digest",
}


def outfit_plan_gateway(
    factory: async_sessionmaker[AsyncSession], grants: Callable[[RowMapping], frozenset[str]],
) -> ToolGateway:
    """Supply grants from trusted product policy at the internal plugin entry point."""
    provider = OutfitPlanProvider(factory)

    def calendar_grants(run: RowMapping) -> frozenset[str]:
        if (not get_settings().ENABLE_OUTFIT_CALENDAR or run["tenant_id"] != run["principal_id"]
                or run["owner_id"] != run["principal_id"]):
            return frozenset()
        return grants(run)

    return ToolGateway(factory, ToolCatalog("aidrobe", [PLAN_MANIFEST]),
                       {PLAN_TOOL: ToolBinding(provider, provider.compensate)}, calendar_grants)


class OutfitPlanProvider:
    supports_idempotency = True

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self.factory = factory

    async def _execution(self, db: AsyncSession, effect: EffectIdentity) -> RowMapping:
        if effect.product_code != "aidrobe" or effect.tenant_id != effect.principal_id:
            raise DomainRejected("tool_permission_denied")
        await set_tenant(db, effect.tenant_id)
        # Lock the same effect that admitted the operation. No domain write can
        # race an uncommitted receipt, a duplicate dispatch or active account purge.
        row = (await db.execute(text("""
            SELECT e.status,e.reconciliation_status,e.arguments_sha256,r.status AS run_status
            FROM agent_tool_executions e JOIN agent_runs r USING (tenant_id,run_id)
            JOIN agent_threads t USING (tenant_id,thread_id) JOIN users u ON u.id=r.principal_id
            WHERE e.tenant_id=:owner AND e.tool_execution_id=:exec AND e.product_code='aidrobe'
                AND e.tool_name=:tool AND r.principal_id=:owner AND t.owner_id=:owner AND t.product_code='aidrobe'
                AND t.status='active' AND t.home_region=:region AND u.deactivated_at IS NULL AND u.purged_at IS NULL
            FOR UPDATE OF e FOR SHARE OF t,r,u
        """), {"owner": effect.principal_id, "exec": effect.execution_id, "tool": PLAN_TOOL,
               "region": get_settings().DURABLE_REGION})).mappings().one_or_none()
        if row is None:
            raise DomainRejected("tool_permission_denied")
        return row

    async def _receipt(self, db: AsyncSession, effect: EffectIdentity) -> RowMapping | None:
        return (await db.execute(text("""
            SELECT a.*,p.id AS current_plan,p.updated_at AS current_updated,p.status AS current_status,
                   p.xmin::text AS current_xmin
            FROM agent_outfit_plan_receipts a LEFT JOIN outfit_plan p
              ON p.id=a.plan_id AND p.user_id=a.tenant_id AND p.outfit_id=a.outfit_id AND p.planned_date=a.planned_date
            WHERE a.tenant_id=:owner AND a.tool_execution_id=:exec
        """), {"owner": effect.principal_id, "exec": effect.execution_id})).mappings().one_or_none()

    @staticmethod
    def _evidence(receipt: RowMapping | None) -> ProviderEvidence:
        if receipt is None:
            # The initial dispatch may still be waiting for this DB connection.
            # Only a durable negative receipt proves final rejection.
            return ProviderEvidence("absent")
        if receipt["rejected"]:
            return ProviderEvidence("rejected")
        if receipt["compensated_at"] is not None:
            return ProviderEvidence("compensated")
        if (receipt["current_plan"] is None or receipt["current_status"] != "planned"
                or receipt["current_updated"] != receipt["plan_updated_at"]
                or receipt["current_xmin"] != receipt["plan_xmin"]):
            return ProviderEvidence("unknown")
        plan_id = receipt["plan_id"]
        return ProviderEvidence("applied", plan_id, {"plan_id": str(plan_id)})

    async def query(self, effect: EffectIdentity) -> ProviderEvidence:
        async with self.factory.begin() as db:
            await self._execution(db, effect)
            return self._evidence(await self._receipt(db, effect))

    async def _reject(self, db: AsyncSession, effect: EffectIdentity) -> ProviderEvidence:
        await db.execute(text("""
            INSERT INTO agent_outfit_plan_receipts(tenant_id,tool_execution_id,rejected) VALUES (:owner,:exec,true)
        """), {"owner": effect.principal_id, "exec": effect.execution_id})
        return ProviderEvidence("rejected")

    async def apply(self, effect: EffectIdentity, arguments: dict[str, Any]) -> ProviderEvidence:
        async with self.factory.begin() as db:
            row = await self._execution(db, effect)
            if bytes(row["arguments_sha256"]) != digest(arguments):
                raise DomainRejected("idempotency_conflict")
            existing = await self._receipt(db, effect)
            if existing is not None:
                return self._evidence(existing)
            if row["status"] not in {"in_flight", "manual_review"} or row["reconciliation_status"] not in {
                "dispatched", "unknown",
            }:
                return ProviderEvidence("unknown")
            if not get_settings().ENABLE_OUTFIT_CALENDAR or row["run_status"] != "running":
                return await self._reject(db, effect)
            repo = SqlAlchemyRecommendationRepository(db)
            outfit = UUID(arguments["outfit_id"])
            planned = date.fromisoformat(arguments["planned_date"])
            if await repo.get_outfit_for_user(outfit, effect.principal_id, for_update=True) is None:
                return await self._reject(db, effect)
            # CreateOutfitPlan only inserts. A conflict with an existing plan
            # (including a cancelled plan) never transfers ownership of that row.
            try:
                async with db.begin_nested():
                    plan = await CreateOutfitPlan(repo).execute(effect.principal_id, outfit, planned)
            except IntegrityError as exc:
                if getattr(exc.orig, "sqlstate", None) != "23505":
                    raise
                return await self._reject(db, effect)
            await db.execute(text("""
                INSERT INTO agent_outfit_plan_receipts
                  (tenant_id,tool_execution_id,plan_id,outfit_id,planned_date,plan_updated_at,plan_xmin)
                SELECT user_id,:exec,id,outfit_id,planned_date,updated_at,xmin::text
                FROM outfit_plan WHERE id=:plan AND user_id=:owner
            """), {"owner": effect.principal_id, "exec": effect.execution_id, "plan": plan.id})
            return ProviderEvidence("applied", plan.id, {"plan_id": str(plan.id)})

    async def compensate(self, effect: EffectIdentity) -> ProviderEvidence:
        async with self.factory.begin() as db:
            execution = await self._execution(db, effect)
            receipt = await self._receipt(db, effect)
            evidence = self._evidence(receipt)
            if evidence.state == "unknown":
                # The receipt is authoritative, but the plan no longer matches the
                # exact version created by this execution. Compensation is rejected,
                # not a delivery whose acknowledgement was lost.
                return ProviderEvidence("rejected")
            if evidence.state != "applied" or receipt is None:
                return evidence
            if not get_settings().ENABLE_OUTFIT_CALENDAR or execution["reconciliation_status"] != "compensating":
                return ProviderEvidence("rejected")
            # WearOutfit holds this same outfit lock before inserting WearHistory.
            repo = SqlAlchemyRecommendationRepository(db)
            if await repo.get_outfit_for_user(receipt["outfit_id"], effect.principal_id, for_update=True) is None:
                return ProviderEvidence("rejected")
            changed = await db.scalar(text("""
                UPDATE outfit_plan p SET status='cancelled',updated_at=clock_timestamp()
                WHERE p.id=:plan AND p.user_id=:owner AND p.outfit_id=:outfit AND p.planned_date=:planned
                    AND p.status='planned' AND p.updated_at=:stamp AND p.xmin::text=:version
                    AND NOT EXISTS (SELECT 1 FROM wear_history w WHERE w.user_id=p.user_id
                        AND w.outfit_id=p.outfit_id AND w.worn_date=p.planned_date)
                RETURNING p.id
            """), {"plan": receipt["plan_id"], "owner": effect.principal_id, "outfit": receipt["outfit_id"],
                   "planned": receipt["planned_date"], "stamp": receipt["plan_updated_at"],
                   "version": receipt["plan_xmin"]})
            if changed is None:
                return ProviderEvidence("rejected")
            await db.execute(text("""
                UPDATE agent_outfit_plan_receipts SET compensated_at=clock_timestamp()
                WHERE tenant_id=:owner AND tool_execution_id=:exec
            """), {"owner": effect.principal_id, "exec": effect.execution_id})
            return ProviderEvidence("compensated")
