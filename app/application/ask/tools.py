"""Dispatch read-only tools for a single Ask turn.

A tool reads the user's own data on the server; it never acts. Unknown tool
names and handler errors are reported back to the model as an error result,
so one bad call cannot fail the whole answer.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

import structlog

from app.application.durable.tool_catalog import ToolCatalog, ToolPolicyError, check_payload
from app.application.ports.llm import ToolResult, ToolSpec

logger = structlog.get_logger(__name__)

ToolHandler = Callable[[dict[str, Any]], Awaitable[ToolResult]]


@dataclass(frozen=True)
class AskTool:
    spec: ToolSpec
    handler: ToolHandler
    # Explicit opt-in for a validated read-only operation. Never memoize
    # setup/verification or an operation that might change domain state.
    cache_key: Callable[[dict[str, Any]], str | None] | None = None


@lru_cache(maxsize=32)
def _read_catalog(specs: tuple[tuple[str, str, str], ...], timeout_ms: int) -> ToolCatalog:
    return ToolCatalog("aidrobe", ({
        "product_code": "aidrobe", "name": name, "version": "1", "description": description,
        "execution_target": "server", "input_schema": json.loads(schema), "output_schema": {"type": "object"},
        "permission_scopes": ["wardrobe:read"], "side_effect_class": "read_only",
        "idempotency_policy": "not_required", "timeout_ms": timeout_ms,
        "retry_policy": {"max_attempts": 1, "strategy": "return_tool_error"},
        "data_classification": "personal", "audit_policy": "turn_metadata",
    } for name, description, schema in specs))


class ToolRegistry:
    def __init__(
        self, tools: Sequence[AskTool] = (), *, scopes: frozenset[str] = frozenset({"wardrobe:read"}),
        timeout_ms: int = 12000,
    ) -> None:
        # The authenticated Ask turn supplies owner-bound handlers and decides which tools exist.
        self.catalog = _read_catalog(tuple(
            (t.spec.name, t.spec.description, json.dumps(dict(t.spec.parameters), sort_keys=True)) for t in tools
        ), timeout_ms)
        self._scopes = scopes
        self._tools = {tool.spec.name: tool for tool in tools}
        self._memo: dict[tuple[str, str], ToolResult] = {}

    @property
    def specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self._tools.values()]

    def __bool__(self) -> bool:
        return bool(self._tools)

    async def execute(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            logger.warning("ask.tool.unknown", tool=name)
            return ToolResult(content={"error": f"unknown tool {name}"}, summary="")
        try:
            manifest = self.catalog.authorize("aidrobe", name, self._scopes, target="server")
            check_payload(manifest["input_schema"], arguments, "tool_input_invalid")
            key = None
            if (tool.cache_key is not None and tool.spec.stage is None
                    and name == "search_wardrobe"):
                normalized = tool.cache_key(arguments)
                if normalized is not None:
                    key = (name, normalized)
                    if key in self._memo:
                        logger.info("ask.tool.cache_hit", tool=name, version=manifest["version"])
                        return replace(deepcopy(self._memo[key]), cache_hit=True)
            # Even an unsuccessful setup may have changed in-memory context
            # before failing. Drop cached reads before attempting it.
            if tool.spec.stage == "setup":
                self._memo.clear()
            async with asyncio.timeout(manifest["timeout_ms"] / 1000):
                result = await tool.handler(arguments)
            check_payload(manifest["output_schema"], result.content, "tool_output_invalid")
            if key is not None and isinstance(result.content, dict) and "error" not in result.content:
                self._memo[key] = deepcopy(result)
            if result.cache_hit:
                logger.info("ask.tool.cache_hit", tool=name, version=manifest["version"])
            else:
                logger.info("ask.tool.finished", tool=name, version=manifest["version"], outcome="returned")
            return result
        except ToolPolicyError as exc:
            # Policy errors are stable codes, not user/provider payloads. Give
            # the model a useful reason instead of retrying a generic failure.
            code = str(exc)
            if code not in {"tool_permission_denied", "tool_input_invalid", "tool_output_invalid"}:
                code = "tool_policy_rejected"
            logger.warning("ask.tool.policy_rejected", tool=name, code=code)
            return ToolResult(content={"error": code}, summary="")
        except Exception as exc:  # a tool failure degrades, it never sinks the answer
            logger.warning("ask.tool.failed", tool=name, error_type=type(exc).__name__)
            return ToolResult(content={"error": "tool failed"}, summary="")
