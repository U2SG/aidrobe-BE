"""Per-run token ceilings stop tool side effects after an over-budget response."""

import json
from typing import Any

import httpx
import pytest

from app.application.ports.llm import ToolResult, ToolSpec
from app.application.ports.llm_context import AskExecutionPolicy, ask_execution_policy
from app.config.settings import Settings
from app.infrastructure.llm.qwen_llm import QwenLlm


async def test_over_budget_tool_response_is_not_executed(monkeypatch: pytest.MonkeyPatch) -> None:
    payloads: list[dict[str, Any]] = []
    original = httpx.AsyncClient

    async def handle(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(200, request=request, json={
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call-over-budget",
                        "type": "function",
                        "function": {"name": "search_wardrobe", "arguments": "{}"},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 90, "completion_tokens": 20, "total_tokens": 110},
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    settings = Settings(
        LLM_PROVIDER="qwen", QWEN_API_KEY="test-key",
        LLM_ASK_TIMEOUT_SECONDS=5, ASK_TOOL_TOTAL_TIMEOUT_SECONDS=5,
    )
    policy = AskExecutionPolicy(
        provider="qwen", model="qwen3.8-flash", route_mode="static",
        route_reason="test", complexity_score=0, max_rounds=5,
        max_total_tokens=100, max_output_tokens_per_round=128, timeout_seconds=5,
    )
    executed: list[str] = []

    async def execute(name: str, arguments: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"items": []}, "searched")

    async with ask_execution_policy(policy):
        result = await QwenLlm(settings).ask_with_tools(
            "Design session: test", "Find a suitable shoe.",
            [ToolSpec("search_wardrobe", "Search wardrobe", {"type": "object"})],
            execute,
        )

    assert payloads[0]["max_tokens"] == 100
    assert result.failure_reason == "budget_exhausted"
    assert result.text == ""
    assert result.tokens_used == 110
    assert executed == []
