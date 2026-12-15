import json
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.durable.control import CONTRACTS
from app.application.durable.dag import DagCall, NodeCall
from app.application.durable.runtime import RunRef
from app.application.durable.tool_catalog import ToolPolicyError
from examples.durable_plugin.adapter import RecordPlugin


async def test_second_product_registration_scopes_and_repeatable_read(postgres_url: str) -> None:
    case = json.loads((CONTRACTS / "fixtures/plugins/record-lookup.json").read_text(encoding="utf-8"))
    product = case["product_code"]
    owner, other, record = (UUID(case[key]) for key in ("principal", "other_principal", "record"))
    engine = create_async_engine(postgres_url)
    try:
        async with async_sessionmaker(engine).begin() as db:
            # The table belongs to the example plugin. The kernel gets only scoped opaque references.
            await db.execute(text("CREATE TEMP TABLE records (tenant uuid, owner_id uuid, id uuid) ON COMMIT DROP"))
            await db.execute(text("INSERT INTO records VALUES (:tenant,:owner,:id)"),
                             {"tenant": owner, "owner": owner, "id": record})

            async def lookup(session, tenant, principal, record_id):
                return await session.scalar(text("""
                    SELECT id FROM records WHERE tenant=:tenant AND owner_id=:owner AND id=:id
                """), {"tenant": tenant, "owner": principal, "id": record_id})

            plugin = RecordPlugin(case["manifest"], lookup)
            registry = plugin.register()
            graph = registry.definition(product, "record.lookup/1")
            node = graph.order()[0]
            ref = RunRef(str(owner), "t", "r", "w", 0)
            call = NodeCall(DagCall(ref, graph.name), node, {"record": str(record)})
            read = registry.reader(product, node.target)
            assert await read(db, call, owner) == await read(db, call, owner) == record
            arguments = {"record_id": str(record)}
            for invalid_product, tenant, principal, scopes, code in (
                ("aidrobe", owner, owner, {"records:read"}, "tool_permission_denied"),
                (product, owner, owner, set(), "tool_permission_denied"),
                (product, other, owner, {"records:read"}, "record_unavailable"),
                (product, owner, other, {"records:read"}, "record_unavailable"),
            ):
                with pytest.raises(ToolPolicyError, match=code):
                    await plugin.read(db, product=invalid_product, tenant=tenant, principal=principal,
                                      scopes=frozenset(scopes), arguments=arguments)
            with pytest.raises(ToolPolicyError, match="tool_input_invalid"):
                await plugin.read(db, product=product, tenant=owner, principal=owner,
                                  scopes=frozenset({"records:read"}), arguments={**arguments, "owner_id": str(other)})
    finally:
        await engine.dispose()
