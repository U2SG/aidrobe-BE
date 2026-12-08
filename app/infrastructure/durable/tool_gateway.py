"""Execute registered effectful tools. Provider IO is always outside the platform transaction."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.durable.plugin import DomainRejected, digest
from app.application.durable.runtime import RunRef
from app.application.durable.tool_catalog import ToolCatalog, ToolPolicyError, check_payload
from app.infrastructure.durable.ledger import set_tenant
from app.infrastructure.durable.runtime_activities import _run
from app.infrastructure.durable.runtime_effects import reserve_tool_execution


@dataclass(frozen=True)
class EffectIdentity:
    tenant_id: UUID
    principal_id: UUID
    product_code: str
    execution_id: UUID


@dataclass(frozen=True)
class ProviderEvidence:
    # "rejected" is a definitive terminal provider receipt for this key.
    # "absent" is only actionable after the original dispatch window expires;
    # an empty lookup can otherwise race a stalled request.
    # "unknown" is not failure: keep the effect in delivery_unknown and query
    # again later. Never translate it directly into another provider apply.
    state: Literal["applied", "absent", "rejected", "pending", "compensated", "unknown"]
    result_ref: UUID | None = None
    output: dict[str, Any] | None = None


class ToolProvider(Protocol):
    # Set only if concurrent/retried submits with the SAME execution_id have one effect.
    supports_idempotency: bool

    async def apply(self, effect: EffectIdentity, arguments: dict[str, Any]) -> ProviderEvidence: ...
    async def query(self, effect: EffectIdentity) -> ProviderEvidence: ...


@dataclass(frozen=True)
class ToolBinding:
    provider: ToolProvider
    compensate: Callable[[EffectIdentity], Awaitable[ProviderEvidence]] | None = None


@dataclass(frozen=True)
class ToolReceipt:
    execution_id: UUID
    status: str
    result_ref: UUID | None
    result_sha256: bytes | None


class ToolGateway:
    """Internal plugin/Activity entry point. The identity policy and bindings are server registrations."""

    def __init__(
        self, factory: async_sessionmaker[AsyncSession], catalog: ToolCatalog,
        bindings: Mapping[str, ToolBinding], grants: Callable[[RowMapping], frozenset[str]],
    ) -> None:
        self.factory = factory
        self.catalog = catalog
        self.bindings = dict(bindings)
        self.grants = grants
        entries = {e["name"]: e for e in catalog.entries()}
        for name, binding in self.bindings.items():
            manifest = entries[name]
            if (manifest["execution_target"] != "server"
                    or manifest["side_effect_class"] in {"device_local", "read_only"}
                    or manifest["idempotency_policy"] != "required"
                    or (binding.compensate is not None) != (manifest["side_effect_class"] == "write_reversible")):
                raise ValueError("invalid effect binding")

    async def receipt(self, ref: RunRef, name: str, key: str) -> ToolReceipt | None:
        """Read a receipt for a call bound to this Run without contacting the provider."""
        async with self.factory.begin() as db:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            tenant = UUID(ref.tenant_id)
            await set_tenant(db, tenant)
            run = await _run(db, ref)
            if run["purged_at"] or run["deactivated_at"] or name not in self.bindings:
                raise DomainRejected("tool_permission_denied")
            try:
                entry = self.catalog.authorize(run["product_code"], name, self.grants(run), target="server")
            except ToolPolicyError as exc:
                raise DomainRejected(str(exc)) from exc
            row = (await db.execute(text("""
                SELECT e.tool_execution_id,e.status,e.result_ref,e.result_sha256,e.reconciliation_status
                FROM agent_tool_executions e
                JOIN agent_runs origin ON origin.tenant_id=e.tenant_id AND origin.run_id=e.run_id
                WHERE e.tenant_id=:tenant AND origin.principal_id=:principal AND e.product_code=:product
                    AND e.tool_name=:name AND e.tool_version=:version AND e.idempotency_key=:key
                    AND (e.run_id=:run OR EXISTS (SELECT 1 FROM agent_tool_calls c
                        WHERE c.tenant_id=e.tenant_id AND c.tool_execution_id=e.tool_execution_id AND c.run_id=:run))
            """), {"tenant": tenant, "run": ref.run_id, "principal": run["principal_id"],
                   "product": run["product_code"], "name": name, "version": entry["version"],
                   "key": key})).mappings().one_or_none()
            if row is None:
                return None
            audit = row["reconciliation_status"]
            state = (
                "in_flight" if audit == "compensating" else
                "delivery_unknown" if audit in {"delivery_unknown", "compensation_unknown"} else
                row["status"]
            )
            return ToolReceipt(row["tool_execution_id"], state,
                               UUID(row["result_ref"]) if row["result_ref"] else None, row["result_sha256"])

    async def invoke(
        self, ref: RunRef, name: str, arguments: dict[str, Any], *, call_id: str, key: str, undo: bool = False,
    ) -> str:
        if not (0 < len(call_id) <= 512 and 0 < len(key) <= 512) or name not in self.bindings:
            raise DomainRejected("tool_input_invalid")
        tenant = UUID(ref.tenant_id)
        binding = self.bindings[name]
        async with self.factory.begin() as db:
            await set_tenant(db, tenant)
            run = await _run(db, ref)
            if run["deactivated_at"] or run["purged_at"]:
                raise DomainRejected("tool_permission_denied")
            try:
                manifest = self.catalog.authorize(run["product_code"], name, self.grants(run), target="server")
                check_payload(manifest["input_schema"], arguments, "tool_input_invalid")
            except ToolPolicyError as exc:
                raise DomainRejected(str(exc)) from exc
            if undo and binding.compensate is None:
                raise DomainRejected("compensation_unavailable")
            if run["status"] != "running" and not await db.scalar(text("""
                SELECT 1 FROM agent_tool_calls WHERE tenant_id=:tenant AND run_id=:run AND tool_call_id=:call
            """), {"tenant": tenant, "run": ref.run_id, "call": call_id}):
                raise DomainRejected("tool_permission_denied")
            # An invalid undo cannot leave a reservation: rejection rolls this transaction back.
            row = await reserve_tool_execution(db, run, manifest, call_id=call_id, key=key, args_hash=digest(arguments))
            run = await _run(db, ref, lock=True)
            if (run["purged_at"] or run["deactivated_at"] or row["tool_version"] != manifest["version"]
                    or not self.grants(run).issuperset(manifest["permission_scopes"])):
                raise DomainRejected("tool_permission_denied")
            effect = EffectIdentity(tenant, run["principal_id"], run["product_code"], row["tool_execution_id"])
            params = {"tenant": tenant, "id": effect.execution_id}
            state, audit = str(row["status"]), row["reconciliation_status"]
            attempt = int(row["attempt"])
            recovering_undo = audit in {"compensating", "compensation_unknown"}
            if undo and row["run_id"] != ref.run_id:
                raise DomainRejected("tool_permission_denied")
            if row["run_id"] != ref.run_id:
                # The secondary Run owns an alias, not permission to drive the original provider operation.
                return "in_flight" if audit == "compensating" else state
            if undo and state == "manual_review" and audit == "compensation_rejected":
                return "manual_review"
            if undo and state not in {"completed", "compensated"} and not recovering_undo:
                raise DomainRejected("effect_not_confirmed")
            if state in {"failed", "compensated"} or (state == "completed" and not undo and not recovering_undo):
                return state
            if not undo and state == "reserved" and run["status"] != "running":
                raise DomainRejected("tool_permission_denied")
            if undo and not recovering_undo:
                action = "compensate"
                await db.execute(text("""
                    UPDATE agent_tool_executions SET reconciliation_status='compensating',started_at=clock_timestamp()
                    WHERE tenant_id=:tenant AND tool_execution_id=:id
                """), params)
            elif state == "reserved":
                action = "apply"
                attempt += 1
                await db.execute(text("""
                    UPDATE agent_tool_executions SET status='in_flight',attempt=:attempt,
                        provider_request_id=tool_execution_id::text,started_at=clock_timestamp(),
                        last_error=NULL,reconciliation_status='dispatched'
                    WHERE tenant_id=:tenant AND tool_execution_id=:id
                """), {**params, "attempt": attempt})
            else:
                action = "query"
        undoing = recovering_undo or action == "compensate"
        timeout = manifest["timeout_ms"] / 1000
        try:
            async with asyncio.timeout(timeout):
                if action == "apply":
                    evidence = await binding.provider.apply(effect, arguments)
                elif action == "compensate" and binding.compensate is not None:
                    evidence = await binding.compensate(effect)
                else:
                    evidence = await binding.provider.query(effect)
        except Exception:
            evidence = ProviderEvidence("unknown")
        if evidence.state == "unknown" and action != "query":
            try:
                async with asyncio.timeout(timeout):
                    evidence = await binding.provider.query(effect)
            except Exception:
                pass
        return await self._record(
            ref, effect, attempt, evidence, undoing=undoing, manifest=manifest,
            safe_retry=binding.provider.supports_idempotency,
        )

    async def _record(
        self, ref: RunRef, effect: EffectIdentity, attempt: int, evidence: ProviderEvidence, *,
        undoing: bool, manifest: dict[str, Any], safe_retry: bool,
    ) -> str:
        result_hash = None
        if undoing:
            if evidence.state == "compensated":
                status, audit = "compensated", "compensated"
            elif evidence.state == "pending":
                status, audit = "in_flight", "compensating"
            elif evidence.state == "unknown":
                status, audit = "in_flight", "compensation_unknown"
            else:
                status, audit = "manual_review", "compensation_rejected"
        elif evidence.state == "applied" and isinstance(evidence.result_ref, UUID):
            try:
                check_payload(manifest["output_schema"], evidence.output, "tool_output_invalid")
                result_hash = digest(evidence.output)
                status, audit = "completed", "confirmed"
            except (ToolPolicyError, TypeError, ValueError):
                status, audit = "manual_review", "invalid_receipt"
        elif evidence.state == "absent":
            retry = safe_retry and attempt < manifest["retry_policy"]["max_attempts"]
            status, audit = ("reserved" if retry else "manual_review"), "provider_absent"
        elif evidence.state == "rejected":
            status, audit = "failed", "provider_rejected"
        elif evidence.state == "pending":
            status, audit = "in_flight", "provider_pending"
        elif evidence.state == "unknown":
            status, audit = "in_flight", "delivery_unknown"
        else:
            status, audit = "manual_review", "unknown"
        async with self.factory.begin() as db:
            await set_tenant(db, effect.tenant_id)
            args = {"tenant": effect.tenant_id, "id": effect.execution_id, "timeout": manifest["timeout_ms"]}
            row = (await db.execute(text("""
                SELECT status,reconciliation_status,attempt,
                    clock_timestamp() < started_at + CAST(:timeout AS double precision) * interval '1 millisecond'
                        AS dispatch_live
                FROM agent_tool_executions
                WHERE tenant_id=:tenant AND tool_execution_id=:id FOR UPDATE
            """), args)).mappings().one()
            await _run(db, ref, lock=True)
            # Never overwrite a winner or a newer dispatch with a stale provider response.
            compensation = row["reconciliation_status"] in {"compensating", "compensation_unknown"}
            mutable = compensation if undoing else not compensation and (
                row["status"] in {"in_flight", "manual_review"} or
                (row["status"] == "reserved" and status == "completed")
            )
            if row["attempt"] != attempt or not mutable:
                if row["status"] == "in_flight" and row["reconciliation_status"] in {
                    "delivery_unknown", "compensation_unknown",
                }:
                    return "delivery_unknown"
                return str(row["status"])
            if (row["dispatch_live"] and row["reconciliation_status"] in {
                "delivery_unknown", "compensation_unknown",
            } and audit in {"provider_absent", "provider_pending", "delivery_unknown", "compensation_unknown"}):
                # Keep an unknown delivery unresolved while its original provider
                # request may still be running; an empty lookup is not a negative receipt.
                return "delivery_unknown"
            if (row["dispatch_live"] and row["reconciliation_status"] in {"dispatched", "compensating"}
                    and audit in {"provider_absent", "provider_pending"}):
                # An early absent/pending lookup cannot revoke a still-valid dispatch,
                # regardless of whether it came from apply() or query().
                return "in_flight"
            await db.execute(text("""
                UPDATE agent_tool_executions SET status=:status,reconciliation_status=:audit,
                    completed_at=CASE WHEN :status IN ('failed','completed','compensated') THEN now()
                                      ELSE completed_at END,
                    last_error=CASE
                        WHEN :status='manual_review'
                          OR :audit IN ('delivery_unknown','compensation_unknown') THEN :audit
                        ELSE NULL END,
                    result_ref=coalesce(:result,result_ref),result_sha256=coalesce(:hash,result_sha256)
                WHERE tenant_id=:tenant AND tool_execution_id=:id
            """), {**args, "status": status, "audit": audit,
                   "result": str(evidence.result_ref) if result_hash else None, "hash": result_hash})
            return "delivery_unknown" if audit in {"delivery_unknown", "compensation_unknown"} else status
