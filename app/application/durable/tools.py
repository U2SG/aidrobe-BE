"""Server catalogue. Authorization uses the server-owned capability, never input.tools."""

from functools import lru_cache
from typing import Any

from app.application.durable.control import frontend_catalog
from app.application.durable.tool_catalog import ToolCatalog

OWNER_ASK_SCOPES = frozenset({"wardrobe:read", "ask:write"})

ASK_TOOL: dict[str, Any] = {
    "name": "aidrobe.ask",
    "version": "2.1.1",
    "product_code": "aidrobe",
    "description": "Ask Aidrobe about the authenticated owner's wardrobe.",
    "execution_target": "server",
    "input_schema": {
        "type": "object", "additionalProperties": False, "required": ["question"],
        "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 2000}},
    },
    "output_schema": {
        "type": "object", "additionalProperties": False, "required": ["answer_id", "item_ids"],
        "properties": {
            "answer_id": {"type": "string", "format": "uuid"},
            "item_ids": {"type": "array", "items": {"type": "string", "format": "uuid"}},
        },
    },
    "permission_scopes": ["ask:write", "wardrobe:read"],
    "side_effect_class": "write_irreversible",
    "idempotency_policy": "required",
    "timeout_ms": 180000,
    "retry_policy": {"max_attempts": 1, "strategy": "reconcile_unknown"},
    "data_classification": "personal",
    "audit_policy": "metadata_and_result_digest",
}


@lru_cache
def aidrobe_catalog() -> ToolCatalog:
    return ToolCatalog("aidrobe", [ASK_TOOL, *frontend_catalog()])

