"""Backend-only registration template. Supply the product's scoped record reader at bootstrap."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.dag import DagDefinition, DagNode, NodeCall
from app.application.durable.tool_catalog import ToolCatalog, ToolPolicyError, check_payload
from app.infrastructure.durable.dag_activities import DagRegistry

OwnedLookup = Callable[[AsyncSession, UUID, UUID, UUID], Awaitable[UUID | None]]


class RecordPlugin:
    def __init__(self, manifest: dict[str, Any], lookup: OwnedLookup) -> None:
        self.catalog = ToolCatalog(manifest["product_code"], [manifest])
        self.lookup = lookup
        self.definition = DagDefinition(self.catalog.product_code, "record.lookup/1", (
            DagNode("lookup", "record.lookup/1", timeout_seconds=3, activity_attempts=1),
        ), "lookup")

    def register(self) -> DagRegistry:
        return DagRegistry([self.definition], {(self.catalog.product_code, "record.lookup/1"): self.read_node})

    async def read(
        self, db: AsyncSession, *, product: str, tenant: UUID, principal: UUID, scopes: frozenset[str],
        arguments: dict[str, Any],
    ) -> dict[str, str]:
        entry = self.catalog.authorize(product, "record.lookup", scopes, target="server")
        check_payload(entry["input_schema"], arguments, "tool_input_invalid")
        async with asyncio.timeout(entry["timeout_ms"] / 1000):
            found = await self.lookup(db, tenant, principal, UUID(arguments["record_id"]))
        if found is None or str(found) != arguments["record_id"]:
            raise ToolPolicyError("record_unavailable")
        output = {"record_id": str(found)}
        check_payload(entry["output_schema"], output, "tool_output_invalid")
        return output

    async def read_node(self, db: AsyncSession, call: NodeCall, principal: UUID) -> UUID:
        # The demo grants reads only to the authenticated personal tenant owner.
        tenant = UUID(call.graph.run.tenant_id)
        grants = frozenset({"records:read"}) if tenant == principal else frozenset[str]()
        result = await self.read(db, product=self.catalog.product_code, tenant=tenant, principal=principal,
                                 scopes=grants, arguments={"record_id": call.inputs.get("record", "")})
        return UUID(result["record_id"])
