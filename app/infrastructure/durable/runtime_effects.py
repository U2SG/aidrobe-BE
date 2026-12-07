"""Reserve a server-catalogued tool in the caller's tenant-scoped transaction."""

from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.plugin import DomainRejected
from app.application.durable.tool_catalog import ToolPolicyError, check_payload
from app.application.durable.tools import OWNER_ASK_SCOPES, aidrobe_catalog


async def reserve_ask_execution(
    session: AsyncSession, run: RowMapping, *, question: str, key: str, args_hash: bytes,
) -> RowMapping:
    if (run["tenant_id"] != run["principal_id"] or run["owner_id"] != run["principal_id"]
            or run["deactivated_at"] or run["purged_at"]):
        raise DomainRejected("tool_permission_denied")
    try:
        manifest = aidrobe_catalog().authorize(run["product_code"], "aidrobe.ask", OWNER_ASK_SCOPES, target="server")
        check_payload(manifest["input_schema"], {"question": question}, "tool_input_invalid")
    except ToolPolicyError as exc:
        raise DomainRejected(str(exc)) from exc
    return await reserve_tool_execution(session, run, manifest, call_id="ask", key=key, args_hash=args_hash)


async def reserve_tool_execution(
    session: AsyncSession, run: RowMapping, manifest: dict[str, Any], *, call_id: str, key: str, args_hash: bytes,
) -> RowMapping:
    """run is the authorized DB record, manifest is selected by server code.

    Repeated calls return the original state/result reference. A reused model
    call ID cannot change the tool or key, even if the second key already exists.
    """
    params = {"tenant": run["tenant_id"], "principal": run["principal_id"], "product": run["product_code"],
              "run": run["run_id"], "call": call_id, "exec": uuid4(), "tool": manifest["name"],
              "version": manifest["version"], "effect_class": manifest["side_effect_class"],
              "key": key, "digest": args_hash}
    # A conflicting alias must roll back even if the caller handles the business error.
    async with session.begin_nested():
        await session.execute(text("""
            INSERT INTO agent_tool_executions (tenant_id,tool_execution_id,run_id,tool_call_id,product_code,
                tool_name,tool_version,idempotency_key,arguments_sha256,side_effect_class,status)
            VALUES (:tenant,:exec,:run,:call,:product,:tool,:version,:key,:digest,:effect_class,'reserved')
            ON CONFLICT DO NOTHING
        """), params)
        rows = (await session.execute(text("""
            SELECT e.tool_execution_id,e.product_code,e.tool_name,e.idempotency_key,e.arguments_sha256,
                   e.status,e.result_ref,r.principal_id,e.tool_version,e.attempt,e.reconciliation_status,
                   e.run_id,e.result_sha256,e.provider_request_id
            FROM agent_tool_executions e JOIN agent_runs r USING (tenant_id,run_id)
            WHERE e.tenant_id=:tenant AND (
                (e.product_code=:product AND e.tool_name=:tool AND e.idempotency_key=:key)
                OR (e.run_id=:run AND e.tool_call_id=:call))
            ORDER BY e.tool_execution_id FOR UPDATE OF e
        """), params)).mappings().all()
        if len(rows) != 1:
            raise DomainRejected("idempotency_conflict")
        row = rows[0]
        if (row["product_code"] != params["product"] or row["tool_name"] != params["tool"]
                or row["idempotency_key"] != key or row["arguments_sha256"] != args_hash
                or row["principal_id"] != params["principal"]):
            raise DomainRejected("idempotency_conflict")
        await session.execute(text("""
            INSERT INTO agent_tool_calls (tenant_id,run_id,tool_call_id,tool_execution_id)
            VALUES (:tenant,:run,:call,:effect) ON CONFLICT DO NOTHING
        """), {**params, "effect": row["tool_execution_id"]})
        bound = await session.scalar(text("""
            SELECT tool_execution_id FROM agent_tool_calls
            WHERE tenant_id=:tenant AND run_id=:run AND tool_call_id=:call
        """), params)
        if bound != row["tool_execution_id"]:
            raise DomainRejected("idempotency_conflict")
        return row
