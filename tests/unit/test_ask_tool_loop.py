"""Butler P0: the Qwen tool-calling loop and the tool registry."""

import asyncio
import json
from dataclasses import replace
from typing import Any

import httpx
import pytest

from app.application.ask.material_scope import deferred_material_prompt
from app.application.ask.tools import AskTool, ToolRegistry
from app.application.ports.llm import ToolResult, ToolSpec
from app.application.ports.llm_context import (
    ASK_TRIP_POLICY_VERSION,
    DESIGNER_CANDIDATE_POLICY_VERSION,
    DESIGNER_CONTEXT_POLICY_VERSION,
    DESIGNER_SCHEDULER_POLICY_VERSION,
    NARRATIVE_EXECUTION_POLICY_VERSION,
    QUALITY_EXECUTION_POLICY_VERSION,
    SELF_CORRECTION_POLICY_VERSION,
    UNIFIED_ASK_POLICY_VERSION,
    AskExecutionPolicy,
    ProviderRequestLedgerError,
    ToolReplayUnsafe,
    ask_candidate_fingerprint,
    ask_execution_policy,
    provider_correlation,
    provider_request_recording,
)
from app.config.settings import Settings
from app.infrastructure.llm.qwen_llm import QwenLlm
from app.infrastructure.llm.tool_loop import _checkpoint_assistant_message, _extract_usage, _restore_tool_call

WEATHER = ToolSpec(
    name="get_weather",
    description="Weather for a day",
    parameters={"type": "object", "properties": {"day": {"type": "string"}}, "required": ["day"]},
)
BRIEF = ToolSpec(
    name="update_design_brief",
    description="Update the current design request",
    parameters={"type": "object"},
    stage="setup",
)
SEARCH = ToolSpec(
    name="search_wardrobe",
    description="Find wardrobe pieces",
    parameters={"type": "object"},
)
VALIDATION = ToolSpec(
    name="validate_outfit",
    description="Check an exact outfit",
    parameters={"type": "object"},
    stage="verification",
)
DESIGN_TOOLS = [BRIEF, WEATHER, SEARCH, VALIDATION]
OPTIONAL_VALIDATION = replace(VALIDATION, stage=None)


def _llm() -> QwenLlm:
    return QwenLlm(Settings(LLM_PROVIDER="qwen", QWEN_API_KEY="k", QWEN_LLM_MODEL="qwen3.8-flash"))


def _route(monkeypatch, replies: list[dict[str, Any]], seen: list[dict[str, Any]]) -> None:
    async_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, request=request, json=replies.pop(0))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=httpx.MockTransport(handler)))


def _reply(content: str = "", calls: list[dict[str, Any]] | None = None, tokens: int = 10) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message}], "usage": {"total_tokens": tokens}}


def _call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _offered_names(payload: dict[str, Any]) -> set[str]:
    return {tool["function"]["name"] for tool in payload.get("tools", [])}


async def test_tool_call_is_executed_and_fed_back(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(
        monkeypatch,
        [_reply(calls=[_call("get_weather", {"day": "tomorrow"})], tokens=40), _reply("穿外套", tokens=60)],
        seen,
    )
    executed: list[tuple[str, dict[str, Any]]] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append((name, args))
        return ToolResult(content={"condition": "小雨", "temperature_c": 14}, summary="看了明天的天气：小雨 14°")

    answer = await _llm().ask_with_tools("sys", "明天穿什么", [WEATHER], execute)

    assert answer.text == "穿外套"
    assert executed == [("get_weather", {"day": "tomorrow"})]
    assert [u.summary for u in answer.used] == ["看了明天的天气：小雨 14°"]
    assert answer.tokens_used == 100 and answer.rounds == 2
    tool_message = seen[1]["messages"][-1]
    assert tool_message["role"] == "tool" and tool_message["tool_call_id"] == "c1"
    assert json.loads(tool_message["content"])["condition"] == "小雨"
    assert seen[0]["enable_thinking"] is False and seen[0]["tool_choice"] == "auto"
    assert answer.tool_trace[0].arguments == {"day": "tomorrow"}
    assert answer.tool_trace[0].result == {"condition": "小雨", "temperature_c": 14}
    assert answer.tool_trace[0].status == "success"
    assert answer.tool_trace[0].duration_ms >= 0


async def test_last_round_forces_an_answer(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    loop_call = _reply(calls=[_call("get_weather", {"day": "today"})])
    _route(monkeypatch, [loop_call, loop_call, _reply("好的")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        return ToolResult(content={}, summary="")

    answer = await _llm().ask_with_tools("sys", "q", [WEATHER], execute, max_rounds=3)

    assert answer.text == "好的" and answer.rounds == 3
    assert [p["tool_choice"] for p in seen] == ["auto", "auto", "none"]
    assert answer.used == []  # tools with an empty summary are not surfaced


async def test_provider_error_returns_empty_text(monkeypatch) -> None:
    async_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request, text="boom")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=httpx.MockTransport(handler)))

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("not reached")

    answer = await _llm().ask_with_tools("sys", "q", [WEATHER], execute)
    assert answer.text == ""
    assert answer.failure_reason == "provider_error"


async def test_registry_reports_unknown_and_failing_tools_to_the_model() -> None:
    async def boom(args: dict[str, Any]) -> ToolResult:
        raise RuntimeError("db down")

    registry = ToolRegistry([AskTool(spec=WEATHER, handler=boom)])

    assert (await registry.execute("nope", {})).content == {"error": "unknown tool nope"}
    assert (await registry.execute("get_weather", {})).content == {"error": "tool_input_invalid"}
    assert (await registry.execute("get_weather", {"day": "today"})).content == {"error": "tool failed"}
    assert [s.name for s in registry.specs] == ["get_weather"]
    assert not ToolRegistry()


async def test_default_budget_reserves_a_round_for_design_validation(monkeypatch) -> None:
    names = ["update_design_brief", "get_weather", "search_wardrobe", "validate_outfit"]
    final = json.dumps({"answer": "这套保留亮色上衣。", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [*[_reply(calls=[_call(name, {}, str(i))]) for i, name in enumerate(names)],
                         _reply(final)], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True}, name)
        if name == "validate_outfit":
            return ToolResult({"valid": True, "positions": [1, 2, 3]}, name)
        return ToolResult({"items": []}, name)

    llm = _llm()
    answer = await llm.ask_with_tools("sys", "按天气调整颜色", DESIGN_TOOLS, execute,
                                      max_rounds=llm.settings.ASK_TOOL_MAX_ROUNDS)
    assert executed == names
    assert answer.text == final and answer.tokens_used == 50
    validation_choice = {"type": "function", "function": {"name": "validate_outfit"}}
    assert [payload["tool_choice"] for payload in seen] == ["auto", "auto", "auto", validation_choice, "none"]
    assert _offered_names(seen[0]) == {"update_design_brief"}
    assert _offered_names(seen[1]) == {tool.name for tool in DESIGN_TOOLS}
    assert _offered_names(seen[3]) == {"validate_outfit"}
    assert len(answer.tool_trace) == 4 and answer.failure_reason is None


async def test_new_ordinary_ask_accounts_for_repeated_prompt_cost(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    first = _reply(calls=[_call("search_wardrobe", {})], tokens=8000)
    first["usage"].update(prompt_tokens=7900, completion_tokens=100)
    _route(monkeypatch, [first], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        # The next full input costs more than the remaining budget. Do not pay
        # another round merely because the tool loop still has rounds left.
        return ToolResult({"items": ["candidate evidence " * 400]}, name)

    policy = AskExecutionPolicy(
        provider="qwen", model="qwen3.8-flash", route_mode="static", route_reason="static_provider",
        complexity_score=0, max_rounds=5, max_total_tokens=16000,
        max_output_tokens_per_round=2048, timeout_seconds=30, policy_version=ASK_TRIP_POLICY_VERSION,
    )
    with ask_execution_policy(policy):
        result = await _llm().ask_with_tools("wardrobe facts " * 100, "What should I wear?", [SEARCH], execute)
    assert len(seen) == 1
    assert result.failure_reason == "budget_exhausted" and result.tokens_used == 8000


async def test_reference_contents_only_reach_provider_after_designer_setup(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked outfit.", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    _route(monkeypatch, [
        _reply(calls=[_call("update_design_brief", {"goal": "Current user goal"}, "setup")]),
        _reply(calls=[_call("validate_outfit", {"positions": [1, 2, 3]}, "check")]),
        _reply(final),
    ], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        if name == "update_design_brief":
            assert args == {"goal": "Current user goal"}
            return ToolResult({"updated": True}, name)
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    with deferred_material_prompt(" PRIVATE_SOURCE_ONLY_AFTER_SETUP"):
        answer = await _llm().ask_with_tools(
            "User-owned design context", "Current user goal", DESIGN_TOOLS, execute, max_rounds=4,
        )
    assert answer.text == final
    assert len(seen) == 3
    assert "PRIVATE_SOURCE" not in json.dumps(seen[0])
    assert _offered_names(seen[0]) == {"update_design_brief"}
    assert seen[0]["tool_choice"] == {"type": "function", "function": {"name": "update_design_brief"}}
    assert all("PRIVATE_SOURCE_ONLY_AFTER_SETUP" in request["messages"][0]["content"] for request in seen[1:])


def _scheduled_policy(*, budget: int = 16_000, version: str = DESIGNER_SCHEDULER_POLICY_VERSION):
    return AskExecutionPolicy(
        provider="qwen", model="qwen3.8-flash", route_mode="static", route_reason="static_provider",
        complexity_score=3, max_rounds=5, max_total_tokens=budget,
        max_output_tokens_per_round=2048, timeout_seconds=30, policy_version=version,
    )


def _usage_reply(*, name=None, args=None, call_id="c", content="", prompt=3000, completion=100):
    reply = _reply(content, [_call(name, args or {}, call_id)] if name else None, prompt + completion)
    reply["usage"].update(prompt_tokens=prompt, completion_tokens=completion)
    return reply


def _unified_tools():
    return [replace(BRIEF, setup_optional=True, replay_policy="reexecute"),
            replace(WEATHER, replay_policy="reexecute"), replace(SEARCH, replay_policy="reexecute"),
            replace(VALIDATION, replay_policy="reexecute")]


async def test_unified_chat_can_answer_in_one_round_without_design(monkeypatch):
    seen: list[dict[str, Any]] = []
    answer = json.dumps({"answer": "今天就舒服一点。", "reply_kind": "general", "referenced_items": []})
    _route(monkeypatch, [_usage_reply(content=answer, prompt=1000)], seen)

    async def execute(name, args):
        raise AssertionError("Chat should not execute any tool")

    with (
        ask_execution_policy(_scheduled_policy(version=UNIFIED_ASK_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        result = await _llm().ask_with_tools("Unified context", "今天有点累", _unified_tools(), execute, json_mode=True)
    assert result.text == answer and result.failure_reason is None and result.rounds == 1
    assert _offered_names(seen[0]) == {"update_design_brief", "search_wardrobe", "get_weather"}
    assert seen[0]["tool_choice"] == "auto"


async def test_unified_read_can_finish_without_setup_or_forced_outfit(monkeypatch):
    seen: list[dict[str, Any]] = []
    answer = json.dumps({"answer": "There is a blue top.", "reply_kind": "item_advice", "referenced_items": [1]})
    _route(monkeypatch, [
        _usage_reply(name="search_wardrobe", call_id="read", prompt=1000),
        _usage_reply(content=answer, prompt=1200),
    ], seen)
    executed = []

    async def execute(name, args):
        executed.append(name)
        assert name == "search_wardrobe"
        return ToolResult({"items": [{"position": 1, "category": "top", "color_main": "blue"}]}, name)

    with (
        ask_execution_policy(_scheduled_policy(version=UNIFIED_ASK_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        result = await _llm().ask_with_tools("Unified context", "Do I own a blue top?", _unified_tools(),
                                             execute, json_mode=True)
    assert result.text == answer and result.failure_reason is None
    assert executed == ["search_wardrobe"]
    assert all("validate_outfit" not in _offered_names(payload) for payload in seen)


async def test_unified_activation_enables_existing_verified_design_scheduler(monkeypatch):
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked outfit.", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1800),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=2000),
        _usage_reply(content=final, prompt=2100),
    ], seen)
    executed = []

    async def execute(name, args):
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, name)
        assert name == "validate_outfit"
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    with (
        ask_execution_policy(_scheduled_policy(version=UNIFIED_ASK_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        result = await _llm().ask_with_tools("Unified context", "Design a complete outfit.", _unified_tools(),
                                             execute, json_mode=True)
    assert result.text == final and result.failure_reason is None
    assert executed == ["update_design_brief", "validate_outfit"]
    assert seen[0]["tool_choice"] == "auto"
    assert _offered_names(seen[1]) == {"validate_outfit"}
    assert not _offered_names(seen[2])


async def test_unified_read_recovery_does_not_invent_a_design_activation(monkeypatch):
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "A blue top.", "reply_kind": "item_advice", "referenced_items": [1]})
    _route(monkeypatch, [
        _usage_reply(name="search_wardrobe", call_id="read", prompt=1000),
        _usage_reply(content=final, prompt=1200),
    ], seen)
    recorder = _MemoryToolRoundRecorder(crash_after_response_round=1)
    executed = []

    async def execute(name, args):
        executed.append(name)
        assert name == "search_wardrobe"
        return ToolResult({"items": [{"position": 1, "category": "top"}]}, name)

    with (
        ask_execution_policy(_scheduled_policy(version=UNIFIED_ASK_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("Unified context", "Find a blue top.", _unified_tools(), execute,
                                         json_mode=True)
        recorder.crash_after_response_round = None
        result = await _llm().ask_with_tools("Unified context", "Find a blue top.", _unified_tools(), execute,
                                             json_mode=True)
    assert result.text == final and result.failure_reason is None
    assert len(seen) == 2 and executed == ["search_wardrobe"]
    assert all("validate_outfit" not in _offered_names(payload) for payload in seen)


async def test_scheduled_designer_reserves_verification_before_optional_search(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked outfit.", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=2800),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=3100),
        _usage_reply(content=final, prompt=3200),
    ], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, name)
        assert name == "validate_outfit"
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    with ask_execution_policy(_scheduled_policy()), deferred_material_prompt(" PRIVATE_REFERENCE"):
        answer = await _llm().ask_with_tools("User design " * 100, "Indoor outfit", DESIGN_TOOLS, execute,
                                             json_mode=True)
    assert executed == ["update_design_brief", "validate_outfit"]
    assert answer.rounds == 3 and answer.text == final and answer.failure_reason is None
    assert answer.tokens_used == 9400
    assert _offered_names(seen[0]) == {"update_design_brief"}
    assert _offered_names(seen[1]) == {"validate_outfit"}
    assert seen[1]["tool_choice"] == {"type": "function", "function": {"name": "validate_outfit"}}
    assert seen[1]["max_tokens"] <= 512
    assert not _offered_names(seen[2]) and "tool_choice" not in seen[2]
    assert "PRIVATE_REFERENCE" not in json.dumps(seen[0])
    assert "PRIVATE_REFERENCE" in seen[1]["messages"][0]["content"]


@pytest.mark.parametrize("ample_budget", [False, True])
async def test_sampled_designer_allows_at_most_one_evidence_round_then_verifies(monkeypatch, ample_budget) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked outfit.", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    replies = [_usage_reply(name="update_design_brief", call_id="setup", prompt=1000 if ample_budget else 4000)]
    if ample_budget:
        replies.append(_reply(calls=[
            _call("search_wardrobe", {"category": "bottom"}, "read1"),
            _call("search_wardrobe", {"category": "top"}, "read2"),
        ], tokens=1100))
    replies += [
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check",
                     prompt=1000 if ample_budget else 4000),
        _usage_reply(content=final, prompt=1000 if ample_budget else 4000),
    ]
    _route(monkeypatch, replies, seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {
                "position_sets": [[1, 2, 3], [1, 4, 3]], "sampled": True,
            }}, name)
        if name == "search_wardrobe":
            return ToolResult({"items": [{"position": 4}]}, name)
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    with (
        ask_execution_policy(_scheduled_policy(version=DESIGNER_CANDIDATE_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        answer = await _llm().ask_with_tools("User design " * 300, "Indoor outfit", DESIGN_TOOLS, execute,
                                             json_mode=True)
    assert answer.text == final and answer.failure_reason is None
    assert executed == (
        ["update_design_brief", "search_wardrobe", "validate_outfit"] if ample_budget
        else ["update_design_brief", "validate_outfit"]
    )
    assert _offered_names(seen[-2]) == {"validate_outfit"}
    assert not _offered_names(seen[-1])


@pytest.mark.parametrize("provider_ignores_weather", [False, True])
async def test_required_weather_stops_without_extra_paid_round_or_unverified_outfit(
    monkeypatch, provider_ignores_weather,
) -> None:
    seen: list[dict[str, Any]] = []
    replies = [_usage_reply(name="update_design_brief", call_id="setup", prompt=2800)]
    if provider_ignores_weather:
        replies.append(_usage_reply(
            content='{"answer":"Made up forecast","reply_kind":"outfit","referenced_items":[1]}',
        ))
    else:
        replies.append(_reply(calls=[
            _call("get_weather", {"day": "tomorrow"}, "weather1"),
            _call("get_weather", {"day": "today"}, "weather2"),
            _call("search_wardrobe", {}, "unoffered"),
        ], tokens=3100))
    _route(monkeypatch, replies, seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True, "weather_required": True}, name)
        assert name == "get_weather"
        return ToolResult({"error": "weather unavailable"}, "")

    with (
        ask_execution_policy(_scheduled_policy(version=DESIGNER_CONTEXT_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        result = await _llm().ask_with_tools("User design " * 100, "Actual tomorrow forecast", DESIGN_TOOLS,
                                             execute, json_mode=True)
    assert result.rounds == 2 and result.failure_reason == "weather_context_unavailable"
    assert not result.text
    assert len(seen) == 2
    assert _offered_names(seen[1]) == {"get_weather"}
    assert seen[1]["tool_choice"] == {"type": "function", "function": {"name": "get_weather"}}
    assert executed == (
        ["update_design_brief"] if provider_ignores_weather else ["update_design_brief", "get_weather"]
    )


async def test_required_weather_success_reserves_validation_and_final(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked outfit.", "reply_kind": "outfit", "referenced_items": [1, 2, 3, 4]})
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=3200),
        _usage_reply(name="get_weather", args={"day": "tomorrow"}, call_id="weather", prompt=3200),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3, 4]}, call_id="check", prompt=3300),
        _usage_reply(content=final, prompt=3300),
    ], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True, "weather_required": True}, name)
        if name == "get_weather":
            return ToolResult({"temperature_c": 4, "kind": "daily_forecast"}, "Forecast")
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    with (
        ask_execution_policy(_scheduled_policy(version=DESIGNER_CONTEXT_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        result = await _llm().ask_with_tools("User design " * 300, "Actual tomorrow forecast", DESIGN_TOOLS,
                                             execute, json_mode=True)
    assert result.text == final and result.failure_reason is None
    assert executed == ["update_design_brief", "get_weather", "validate_outfit"]
    assert _offered_names(seen[1]) == {"get_weather"}
    assert _offered_names(seen[2]) == {"validate_outfit"}
    assert not _offered_names(seen[3])


async def test_scheduled_designer_bounds_setup_rejection_to_one_repair(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup1", prompt=2800),
        _usage_reply(name="update_design_brief", call_id="setup2", prompt=3000),
    ], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        assert name == "update_design_brief"
        return ToolResult({"error": "task_plan_conflicts_with_user_scope"}, "")

    with ask_execution_policy(_scheduled_policy()), deferred_material_prompt(" PRIVATE_REFERENCE"):
        answer = await _llm().ask_with_tools("User design " * 100, "Indoor outfit", DESIGN_TOOLS, execute,
                                             json_mode=True)
    assert len(seen) == 2 and answer.rounds == 2
    assert answer.failure_reason == "design_setup_rejected"
    assert not answer.text and answer.tokens_used == 6000
    assert all("PRIVATE_REFERENCE" not in json.dumps(request) for request in seen)


async def test_scheduled_designer_without_probe_keeps_weather_and_search_tools(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked outfit.", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=100),
        _usage_reply(name="get_weather", call_id="weather", prompt=100),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=100),
        _usage_reply(content=final, prompt=100),
    ], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        if name == "update_design_brief":
            return ToolResult({"updated": True}, name)
        if name == "get_weather":
            return ToolResult({"temperature_c": 20}, name)
        return ToolResult({"valid": True}, name)

    with ask_execution_policy(_scheduled_policy()):
        answer = await _llm().ask_with_tools("sys", "Check weather first", DESIGN_TOOLS, execute, json_mode=True)
    assert {"get_weather", "search_wardrobe"}.issubset(_offered_names(seen[1]))
    assert answer.text == final and answer.rounds == 4


async def test_scheduled_design_does_not_dispatch_obviously_unaffordable_input(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [_usage_reply(name="update_design_brief", prompt=2800, completion=100)], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, name)

    with ask_execution_policy(_scheduled_policy(budget=3200)), deferred_material_prompt("reference " * 200):
        answer = await _llm().ask_with_tools("sys " * 100, "Indoor outfit", DESIGN_TOOLS, execute, json_mode=True)
    assert len(seen) == 1 and answer.tokens_used == 2900 and answer.rounds == 1
    assert answer.failure_reason == "budget_exhausted"


async def test_direct_reference_validation_reserves_first_round_and_finishes(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "已核实三件衣物。", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    _route(monkeypatch, [_reply(calls=[_call("validate_outfit", {"positions": [1, 2, 3]})]), _reply(final)], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        assert args["positions"] == [1, 2, 3]
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    answer = await _llm().ask_with_tools("sys", "室内核实一套完整搭配", [WEATHER, SEARCH, VALIDATION], execute,
                                         max_rounds=2)
    assert executed == ["validate_outfit"]
    assert _offered_names(seen[0]) == {"validate_outfit"}
    assert seen[0]["tool_choice"] == {"type": "function", "function": {"name": "validate_outfit"}}
    assert seen[1]["tool_choice"] == "none"
    assert answer.text == final and answer.rounds == 2


async def test_design_rejects_validation_before_updating_the_brief(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({
        "answer": "保留毛衣，换一双鞋。", "reply_kind": "outfit", "referenced_items": [1, 2, 4],
    })
    _route(monkeypatch, [
        _reply(calls=[_call("validate_outfit", {"positions": [1, 2, 3]})]),
        _reply(calls=[_call("update_design_brief", {"change_positions": [3]})]),
        _reply(calls=[_call("validate_outfit", {"positions": [1, 2, 4]})]),
        _reply(final),
    ], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True}, name)
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    answer = await _llm().ask_with_tools("sys", "根据穿着感受换鞋", DESIGN_TOOLS, execute)

    assert executed == ["update_design_brief", "validate_outfit"]
    assert _offered_names(seen[0]) == _offered_names(seen[1]) == {"update_design_brief"}
    assert answer.tool_trace[0].tool == "validate_outfit"
    assert answer.tool_trace[0].status == "error"
    assert answer.tool_trace[0].result["error"]
    assert seen[-1]["tool_choice"] == "none"
    assert answer.text == final and answer.rounds == 4


async def test_reserved_validation_round_rejects_an_additional_wardrobe_search(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({
        "answer": "还没核实好新搭配，请再确认鞋子。", "reply_kind": "general", "referenced_items": [],
    })
    _route(monkeypatch, [
        _reply(calls=[_call("update_design_brief", {})]),
        _reply(calls=[_call("get_weather", {"place": "苏州"})]),
        _reply(calls=[_call("search_wardrobe", {"category": "shoes"})]),
        _reply(calls=[_call("search_wardrobe", {"category": "outerwear"})]),
        _reply(final),
    ], seen)
    executed: list[tuple[str, dict[str, Any]]] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append((name, args))
        return ToolResult({"updated": True} if name == "update_design_brief" else {"items": []}, name)

    answer = await _llm().ask_with_tools("sys", "按苏州行程调整", DESIGN_TOOLS, execute)

    assert [name for name, _ in executed] == ["update_design_brief", "get_weather", "search_wardrobe"]
    assert _offered_names(seen[3]) == {"validate_outfit"}
    assert answer.tool_trace[-1].tool == "search_wardrobe"
    assert answer.tool_trace[-1].arguments == {"category": "outerwear"}
    assert answer.tool_trace[-1].status == "error"
    assert answer.tool_trace[-1].result["error"]
    assert json.loads(seen[-1]["messages"][-1]["content"])["error"]
    assert seen[-1]["tool_choice"] == "none"
    assert answer.text == final and answer.rounds == 5


@pytest.mark.parametrize("retry_valid", [True, False])
async def test_reserved_validation_failure_gets_one_bounded_repair_round(monkeypatch, retry_valid: bool) -> None:
    seen: list[dict[str, Any]] = []
    final = "已核实调整后的搭配" if retry_valid else "这套仍偏正式，需要再调整"
    _route(monkeypatch, [
        _reply(calls=[_call("update_design_brief", {})]),
        _reply(calls=[_call("get_weather", {"place": "苏州"})]),
        _reply(calls=[_call("search_wardrobe", {"category": "shoes"})]),
        _reply(calls=[_call("validate_outfit", {"positions": [1, 2, 3]})]),
        _reply(calls=[_call("validate_outfit", {"positions": [1, 2, 4]})]),
        _reply(final),
    ], seen)
    checks: list[list[int]] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        if name == "update_design_brief":
            return ToolResult({"updated": True}, "")
        if name == "validate_outfit":
            checks.append(args["positions"])
            valid = len(checks) == 2 and retry_valid
            return ToolResult({"valid": True} if valid else {"valid": False, "error": "too formal"}, "")
        return ToolResult({"items": []}, "")

    answer = await _llm().ask_with_tools("sys", "按穿着感受重新设计", DESIGN_TOOLS, execute)

    assert checks == [[1, 2, 3], [1, 2, 4]]
    assert _offered_names(seen[3]) == _offered_names(seen[4]) == {"validate_outfit"}
    validation_choice = {"type": "function", "function": {"name": "validate_outfit"}}
    assert seen[3]["tool_choice"] == seen[4]["tool_choice"] == validation_choice
    assert seen[5]["tool_choice"] == "none"
    assert answer.tool_trace[3].status == "error"
    assert answer.tool_trace[4].status == ("success" if retry_valid else "error")
    assert answer.text == final and answer.rounds == len(seen) == 6


async def test_design_can_ask_a_general_clarification_before_validation(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "这次要换鞋还是换外套？", "reply_kind": "general", "referenced_items": []})
    _route(monkeypatch, [_reply(calls=[_call("update_design_brief", {})]), _reply(final)], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"updated": True}, "")

    answer = await _llm().ask_with_tools("sys", "想调整得更合适", DESIGN_TOOLS, execute)

    assert executed == ["update_design_brief"]
    assert answer.text == final and answer.rounds == 2
    assert not any(entry.tool == "validate_outfit" for entry in answer.tool_trace)


@pytest.mark.parametrize("arguments", ['{bad json', '[]', 'null', '{"limit":NaN}', '{"limit":Infinity}'])
async def test_invalid_arguments_are_traced_without_executing_defaults(monkeypatch, arguments: str) -> None:
    seen: list[dict[str, Any]] = []
    call = _call("get_weather", {})
    call["function"]["arguments"] = arguments
    _route(monkeypatch, [_reply(calls=[call]), _reply("请确认城市")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("invalid arguments must not execute a default lookup")

    answer = await _llm().ask_with_tools("sys", "q", [WEATHER], execute)
    assert answer.used == []
    assert answer.tool_trace[0].status == "error"
    assert answer.tool_trace[0].result == {"error": "tool arguments must be a JSON object"}
    assert json.loads(seen[1]["messages"][-1]["content"])["error"]


async def test_invalid_outfit_without_error_text_is_still_a_failed_trace(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [_reply(calls=[_call("validate_outfit", {"positions": [1, 2]})]), _reply("还缺鞋")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        return ToolResult({"valid": False, "missing_categories": ["shoes"]}, "")

    answer = await _llm().ask_with_tools("sys", "q", [WEATHER, OPTIONAL_VALIDATION], execute)
    assert answer.used == []
    assert answer.tool_trace[0].status == "error"
    assert answer.tool_trace[0].result["missing_categories"] == ["shoes"]


async def test_tool_deadline_preserves_interrupted_execution(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [_reply(calls=[_call("get_weather", {"day": "today"})])], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        await asyncio.Event().wait()
        raise AssertionError("deadline should interrupt the tool")

    llm = _llm()
    llm.settings.ASK_TOOL_TOTAL_TIMEOUT_SECONDS = 0.02
    answer = await llm.ask_with_tools("sys", "q", [WEATHER], execute)
    assert answer.text == "" and answer.used == []
    assert answer.failure_reason == "deadline_exceeded"
    assert answer.tool_trace[0].status == "error"
    assert answer.tool_trace[0].result == {"error": "tool execution interrupted"}
    assert answer.tokens_used == 10


async def test_trace_is_bounded_without_losing_failed_status(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [_reply(calls=[_call("validate_outfit", {})]), _reply("无法核实")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        return ToolResult({"valid": False, "detail": "x" * 20_000}, "")

    answer = await _llm().ask_with_tools("sys", "q", [WEATHER, OPTIONAL_VALIDATION], execute)
    assert answer.tool_trace[0].status == "error"
    assert answer.tool_trace[0].result["truncated"] is True
    assert len(answer.tool_trace[0].result["preview"]) == 12_000


async def test_single_piece_tools_complete_in_three_provider_calls(monkeypatch) -> None:
    # Script the observed inefficient five-round pattern, then the scoped path
    # using the same evidence and final answer. These are mock token values.
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "穿白衬衫。", "reply_kind": "item_advice", "referenced_items": [1]})
    weather = _reply(calls=[_call("get_weather", {"day": "today"})], tokens=100)
    search = _reply(calls=[_call("search_wardrobe", {"category": "top"})], tokens=120)
    invalid = _reply(calls=[_call("validate_outfit", {"positions": [1]})], tokens=110)
    finish = _reply(final, tokens=140)
    # Use a fresh transport per run; _route wraps httpx.AsyncClient.
    original_client = httpx.AsyncClient
    _route(monkeypatch, [weather, invalid, search, invalid, finish], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == "validate_outfit":
            return ToolResult({"error": "tool_input_invalid"}, "")
        return ToolResult({"temperature_c": 28} if name == "get_weather" else {"positions": [1]}, name)

    baseline = await _llm().ask_with_tools("standard", "q", [WEATHER, SEARCH, OPTIONAL_VALIDATION], execute)
    assert baseline.text == final and baseline.rounds == 5 and baseline.tokens_used == 580
    assert executed == ["get_weather", "validate_outfit", "search_wardrobe", "validate_outfit"]

    monkeypatch.setattr(httpx, "AsyncClient", original_client)
    seen.clear()
    executed.clear()
    _route(monkeypatch, [weather, search, finish], seen)
    answer = await _llm().ask_with_tools("single piece only", "只推荐一件上衣", [WEATHER, SEARCH], execute)
    assert executed == ["get_weather", "search_wardrobe"]
    assert answer.text == baseline.text and answer.rounds == 3 and answer.tokens_used == 360
    assert all(_offered_names(payload) == {"get_weather", "search_wardrobe"} for payload in seen)


async def test_unavailable_tool_is_never_executed_and_repeat_shortens_loop(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    invalid = _reply(calls=[_call("validate_outfit", {"positions": [1]})])
    _route(monkeypatch, [invalid, invalid, _reply("只推荐衬衫")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("unadvertised tool must not reach executor")

    answer = await _llm().ask_with_tools("single piece only", "q", [WEATHER, SEARCH], execute)
    assert answer.rounds == 3 and answer.tokens_used == 30
    assert answer.text == "只推荐衬衫" and not answer.used
    assert [entry.result for entry in answer.tool_trace] == [
        {"error": "tool_not_available"}, {"error": "tool_not_available"},
    ]
    assert seen[-1]["tool_choice"] == "none"


async def test_first_unavailable_tool_does_not_skip_needed_weather(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[_call("validate_outfit", {"positions": [1]})]),
        _reply(calls=[_call("get_weather", {"day": "today"})]),
        _reply("穿衬衫"),
    ], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"temperature_c": 28}, "天气")

    answer = await _llm().ask_with_tools("single piece only", "q", [WEATHER], execute)
    assert executed == ["get_weather"]
    assert answer.rounds == 3 and answer.text == "穿衬衫"
    assert answer.tool_trace[0].result == {"error": "tool_not_available"}


async def test_read_only_lane_finishes_when_repeat_adds_no_evidence(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    weather = _reply(calls=[_call("get_weather", {"day": "today"})])
    _route(monkeypatch, [weather, weather, _reply("穿白衬衫")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        return ToolResult({"temperature_c": 28}, "天气")

    answer = await _llm().ask_with_tools("single piece only", "q", [WEATHER, SEARCH], execute)
    assert answer.rounds == 3 and answer.text == "穿白衬衫"
    assert seen[-1]["tool_choice"] == "none"
    assert len(answer.tool_trace) == 2


async def test_verified_comparison_finishes_normal_ask_without_another_tool_round(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "选蓝色下装。", "reply_kind": "outfit", "referenced_items": [1, 4, 3]})
    _route(monkeypatch, [
        _reply(calls=[_call("validate_outfit", {"positions": [1, 2, 3], "alternative_positions": [1, 4, 3]})]),
        _reply(final),
    ], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        assert name == "validate_outfit"
        return ToolResult({
            "valid": True, "positions": [1, 2, 3],
            "comparison": {"stage": "candidate_comparison", "other_positions": [1, 3, 4]},
        }, "checked")

    result = await _llm().ask_with_tools(
        "sys", "比较两套搭配", [WEATHER, SEARCH, OPTIONAL_VALIDATION], execute, json_mode=True,
    )
    assert result.text == final
    assert result.rounds == 2 and result.failure_reason is None
    assert seen[-1]["tool_choice"] == "none"
    assert "Both candidate sets have been independently checked" in seen[-1]["messages"][0]["content"]


async def test_malformed_final_json_repairs_once_without_reexecuting_tools(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "穿白衬衫。", "reply_kind": "item_advice", "referenced_items": [1]})
    _route(monkeypatch, [
        _reply(calls=[_call("get_weather", {"day": "today"})], tokens=100),
        _reply("穿白衬衫。", tokens=120),
        _reply(final, tokens=140),
    ], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"temperature_c": 28}, "天气")

    result = await _llm().ask_with_tools("sys", "q", [WEATHER, SEARCH], execute, json_mode=True)
    assert result.text == final and result.failure_reason is None
    assert executed == ["get_weather"]
    assert result.rounds == 3 and result.tokens_used == 360
    assert seen[-1]["tool_choice"] == "none"
    assert seen[-1]["temperature"] == 0
    assert seen[-1]["messages"][1]["content"] == "q"
    assert seen[-1]["messages"][-1]["role"] == "tool"
    assert seen[-1]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("bad", [
    "not JSON", "{}", '{"answer":"", "reply_kind":"general", "referenced_items":[]}',
    '{"answer":"ok","reply_kind":"bad","referenced_items":[]}',
    '{"answer":"ok","reply_kind":"item_advice","referenced_items":["1"]}',
])
async def test_invalid_final_repair_remains_fail_closed(monkeypatch, bad: str) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [_reply(bad), _reply(bad)], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("format repair must not execute tools")

    result = await _llm().ask_with_tools("sys", "q", [WEATHER], execute, json_mode=True)
    assert result.text == "{}" and result.failure_reason == "invalid_output"
    assert result.rounds == 2 and result.tokens_used == 20
    assert seen[-1]["tool_choice"] == "none"


async def test_json_repair_respects_round_limit(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [_reply("invalid")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("must not execute")

    result = await _llm().ask_with_tools("sys", "q", [WEATHER], execute, json_mode=True, max_rounds=1)
    assert result.text == "{}" and result.failure_reason == "invalid_output"
    assert result.rounds == 1 and len(seen) == 1


async def test_exact_fenced_json_envelope_does_not_need_extra_model_call(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "穿白衬衫。", "reply_kind": "item_advice", "referenced_items": [1]})
    _route(monkeypatch, [_reply("\x60\x60\x60json\n" + final + "\n\x60\x60\x60")], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("must not execute")

    result = await _llm().ask_with_tools("sys", "q", [WEATHER], execute, json_mode=True)
    assert result.text == final and result.rounds == 1


async def test_json_repair_ignores_provider_tool_call_when_tools_are_disabled(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply("invalid"),
        _reply(calls=[_call("get_weather", {"day": "today"})]),
    ], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("disabled tools must never execute during repair")

    result = await _llm().ask_with_tools("sys", "q", [WEATHER], execute, json_mode=True)
    assert result.text == "{}" and result.failure_reason == "invalid_output"
    assert result.rounds == 2 and result.tokens_used == 20 and result.tool_trace == []
    assert seen[-1]["tool_choice"] == "none"

async def test_single_piece_weather_tool_is_removed_after_first_success(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[_call("get_weather", {"day": "today"})], tokens=100),
        _reply("穿白衬衫。", tokens=120),
    ], seen)
    executed: list[str] = []
    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"temperature_c": 27}, "天气")

    weather_once = replace(WEATHER, max_successful_calls=1)
    result = await _llm().ask_with_tools("single-piece contract", "只推荐一件上衣",
                                         [weather_once, SEARCH], execute)
    assert result.text == "穿白衬衫。" and result.rounds == 2
    assert result.tokens_used == 220 and executed == ["get_weather"]
    assert _offered_names(seen[0]) == {"get_weather", "search_wardrobe"}
    assert _offered_names(seen[1]) == {"search_wardrobe"}
    assert seen[1]["tool_choice"] == "auto"


async def test_single_piece_wardrobe_search_is_removed_after_first_success(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[_call("search_wardrobe", {"category": "top"})], tokens=100),
        _reply("推荐白色上衣。", tokens=120),
    ], seen)
    executed: list[str] = []
    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"items": [{"position": 1, "category": "top"}]}, "找到一件上衣")

    search_once = replace(SEARCH, max_successful_calls=1)
    result = await _llm().ask_with_tools("single-piece contract", "只推荐一件上衣",
                                         [WEATHER, search_once], execute)
    assert result.text == "推荐白色上衣。" and result.rounds == 2
    assert result.tokens_used == 220 and executed == ["search_wardrobe"]
    assert _offered_names(seen[0]) == {"get_weather", "search_wardrobe"}
    assert _offered_names(seen[1]) == {"get_weather"}


async def test_failed_search_does_not_consume_successful_call_budget(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[_call("search_wardrobe", {"category": "top"})]),
        _reply(calls=[_call("search_wardrobe", {"category": "top", "text": "white"})]),
        _reply("没有找到合适的单品。"),
    ], seen)
    attempts = 0
    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return ToolResult({"error": "temporary read failure"}, "")
        return ToolResult({"items": [{"position": 1, "category": "top"}]}, "找到一件上衣")

    result = await _llm().ask_with_tools(
        "single-piece contract", "只推荐一件上衣",
        [replace(SEARCH, max_successful_calls=1)], execute,
    )
    assert attempts == 2 and result.rounds == 3
    assert _offered_names(seen[1]) == {"search_wardrobe"}


async def test_failed_weather_does_not_consume_successful_call_budget(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[_call("get_weather", {"day": "today"})]),
        _reply(calls=[_call("get_weather", {"day": "today"})]),
        _reply("穿衬衫。"),
    ], seen)
    attempts = 0
    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return ToolResult({"error": "weather unavailable"}, "")
        return ToolResult({"temperature_c": 27}, "天气")

    result = await _llm().ask_with_tools(
        "single-piece contract", "只推荐一件上衣",
        [replace(WEATHER, max_successful_calls=1)], execute,
    )
    assert attempts == 2 and result.text == "穿衬衫。" and result.rounds == 3
    assert _offered_names(seen[1]) == {"get_weather"}


async def test_duplicate_weather_calls_in_one_provider_round_execute_only_once(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[
            _call("get_weather", {"day": "today"}, "weather-1"),
            _call("get_weather", {"day": "now"}, "weather-2"),
        ]),
        _reply("穿衬衫。"),
    ], seen)
    executed: list[str] = []
    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"temperature_c": 27}, "天气")

    result = await _llm().ask_with_tools(
        "single-piece contract", "只推荐一件上衣",
        [replace(WEATHER, max_successful_calls=1)], execute,
    )
    assert executed == ["get_weather"] and result.rounds == 2
    assert result.tool_trace[1].result["error"] == "tool_call_limit_reached"
    assert result.tool_trace[1].status == "error"
    assert json.loads(seen[1]["messages"][-1]["content"])["error"] == "tool_call_limit_reached"


@pytest.mark.parametrize("usage,expected", [
    ({"total_tokens": 12, "prompt_tokens": 9, "completion_tokens": 3}, (12, 9, 3)),
    ({"prompt_tokens": 8, "completion_tokens": 2}, (10, 8, 2)),
    ({"total_tokens": 7, "prompt_tokens": -1, "completion_tokens": 0}, (7, 0, 0)),
    (None, (0, 0, 0)),
])
def test_provider_usage_is_split_without_guessing_missing_counts(usage, expected) -> None:
    assert _extract_usage({"usage": usage}) == expected


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_tool_call_limit_must_be_a_positive_integer(limit) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        replace(WEATHER, max_successful_calls=limit)


class _MemoryToolRoundRecorder:
    def __init__(
        self, *, crash_on_start: int | None = None, crash_after_response_round: int | None = None,
    ) -> None:
        self.crash_on_start = crash_on_start
        self.crash_after_response_round = crash_after_response_round
        self.start_count = 0
        self.rows: dict[str, dict[str, Any]] = {}

    async def started(
        self, request_attempt_id, *, provider, model, operation, client_request_id,
    ) -> None:
        self.start_count += 1
        if self.start_count == self.crash_on_start:
            raise RuntimeError("simulated process interruption")
        self.rows[str(request_attempt_id)] = {
            "request_attempt_id": request_attempt_id,
            "provider": provider,
            "model": model,
            "operation": operation,
            "status": "dispatching",
            "stored": False,
            "tool_receipts": {},
        }

    async def response_received(
        self, request_attempt_id, *, provider_request_id, response_id, response_model=None,
        stored, http_status, tokens_used, round_number=None, assistant_message=None,
        round_status=None, prompt_tokens=None, completion_tokens=None,
    ) -> None:
        row = self.rows[str(request_attempt_id)]
        row.update({
            "status": "response_received",
            "response_id": response_id,
            "stored": stored,
            "tokens_used": tokens_used,
            "round_number": round_number,
            "assistant_message": assistant_message,
            "round_status": round_status,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        })
        if round_number == self.crash_after_response_round:
            raise RuntimeError("simulated crash after durable response checkpoint")

    async def record_tool_receipt(self, request_attempt_id, *, call_id, receipt) -> None:
        self.rows[str(request_attempt_id)]["tool_receipts"][call_id] = receipt

    async def complete_tool_round(self, request_attempt_id) -> None:
        self.rows[str(request_attempt_id)]["round_status"] = "tools_completed"

    async def load_tool_rounds(self) -> list[dict[str, Any]]:
        rows = [
            row for row in self.rows.values()
            if row["operation"] == "tool_round" and row["status"] == "response_received"
            and row.get("assistant_message") is not None
        ]
        return sorted(rows, key=lambda row: row["round_number"])

    async def failed(self, request_attempt_id, *, error_type) -> None:
        self.rows[str(request_attempt_id)]["status"] = "failed"

    async def mark_retrieved(self, request_attempt_id) -> None:
        self.rows[str(request_attempt_id)]["status"] = "retrieved"


async def test_tool_round_recovery_reexecutes_read_tools_and_rebuilds_chat_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote = "明天只换鞋，其他保持不变"
    seen: list[dict[str, Any]] = []
    replies = [
        _reply(calls=[_call("search_wardrobe", {"category": "shoes"})], tokens=40),
        _reply("已找到合适的鞋。", tokens=60),
    ]
    _route(monkeypatch, replies, seen)
    recorder = _MemoryToolRoundRecorder(crash_on_start=2)
    tool = replace(SEARCH, replay_policy="reexecute")
    executed: list[dict[str, Any]] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        assert name == "search_wardrobe"
        executed.append(args)
        return ToolResult({"items": [{"position": 2}]}, "找到了鞋子")

    llm = _llm()
    with provider_correlation("test-execution"), provider_request_recording(recorder):
        with pytest.raises(ProviderRequestLedgerError):
            await llm.ask_with_tools("sys", quote, [tool], execute)
        stored = next(iter(recorder.rows.values()))
        assert stored["round_status"] == "tools_completed"
        assert stored["assistant_message"]["content"] == ""
        assert "position" not in json.dumps(stored["tool_receipts"], ensure_ascii=False)
        recorder.crash_on_start = None
        answer = await llm.ask_with_tools("sys", quote, [tool], execute)

    assert answer.text == "已找到合适的鞋。"
    assert answer.tokens_used == 100 and answer.rounds == 2
    assert executed == [{"category": "shoes"}, {"category": "shoes"}]
    assert seen[1]["messages"][-2]["role"] == "assistant"
    assert seen[1]["messages"][-2]["content"] == ""
    assert seen[1]["messages"][-2]["tool_calls"][0]["function"]["name"] == "search_wardrobe"
    assert json.loads(seen[1]["messages"][-1]["content"]) == {"items": [{"position": 2}]}


async def test_scheduled_designer_recovery_rebuilds_probe_without_repeating_setup(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked.", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1000),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=1200),
        _usage_reply(content=final, prompt=1100),
    ], seen)
    recorder = _MemoryToolRoundRecorder(crash_on_start=2)
    tools = [replace(tool, replay_policy="reexecute") for tool in DESIGN_TOOLS]

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, name)
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    with (
        ask_execution_policy(_scheduled_policy()), deferred_material_prompt(" PRIVATE_REFERENCE"),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("sys " * 100, "Indoor outfit", tools, execute, json_mode=True)
        recorder.crash_on_start = None
        answer = await _llm().ask_with_tools("sys " * 100, "Indoor outfit", tools, execute, json_mode=True)
    assert len(seen) == 3 and answer.text == final
    assert _offered_names(seen[1]) == {"validate_outfit"}
    assert not _offered_names(seen[2])
    assert answer.tokens_used == 3600


@pytest.mark.parametrize("changed", ["initial", "tool_result", "position_map", "unchanged"])
async def test_v3_designer_recovery_refuses_changed_position_or_tool_evidence(monkeypatch, changed) -> None:
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked.", "reply_kind": "outfit", "referenced_items": [1, 2, 3]})
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1000),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=1200),
        _usage_reply(content=final, prompt=1100),
    ], seen)
    recorder = _MemoryToolRoundRecorder(crash_on_start=2)
    tools = [replace(tool, replay_policy="reexecute") for tool in DESIGN_TOOLS]
    changed_result = False
    changed_map = False

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        if name == "update_design_brief":
            return ToolResult(
                {"updated": True, "candidate_probe": {"position_sets": [[1, 2, 4 if changed_result else 3]]}},
                name, replay_context_sha256="b" * 64 if changed_map else "a" * 64,
            )
        return ToolResult({"valid": True, "positions": args["positions"]}, name)

    with (
        ask_execution_policy(_scheduled_policy(version=DESIGNER_CANDIDATE_POLICY_VERSION)),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        with ask_candidate_fingerprint("a" * 64), pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("sys " * 100, "Indoor outfit", tools, execute, json_mode=True)
        stored = next(iter(recorder.rows.values()))
        assert stored["assistant_message"]["candidate_snapshot_sha256"] == "a" * 64
        receipt = dict(stored["tool_receipts"])
        recorder.crash_on_start = None
        changed_result = changed == "tool_result"
        changed_map = changed == "position_map"
        with ask_candidate_fingerprint("b" * 64 if changed == "initial" else "a" * 64):
            if changed != "unchanged":
                with pytest.raises(ToolReplayUnsafe):
                    await _llm().ask_with_tools("sys " * 100, "Indoor outfit", tools, execute, json_mode=True)
                assert len(seen) == 1
                assert stored["tool_receipts"] == receipt
            else:
                answer = await _llm().ask_with_tools("sys " * 100, "Indoor outfit", tools, execute, json_mode=True)
                assert answer.text == final and answer.tokens_used == 3600
                assert len(seen) == 3


async def test_required_weather_failure_recovery_does_not_dispatch_again(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1000),
        _usage_reply(name="get_weather", args={"day": "tomorrow"}, call_id="weather", prompt=1200),
    ], seen)
    recorder = _MemoryToolRoundRecorder(crash_after_response_round=2)
    tools = [replace(tool, replay_policy="reexecute") for tool in DESIGN_TOOLS]

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        if name == "update_design_brief":
            return ToolResult({"updated": True, "weather_required": True}, name)
        assert name == "get_weather"
        return ToolResult({"error": "weather unavailable"}, "")

    with (
        ask_execution_policy(_scheduled_policy(version=DESIGNER_CONTEXT_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("sys " * 100, "Actual forecast", tools, execute, json_mode=True)
        recorder.crash_after_response_round = None
        result = await _llm().ask_with_tools("sys " * 100, "Actual forecast", tools, execute, json_mode=True)
    assert len(seen) == 2 and result.rounds == 2 and result.tokens_used == 2400
    assert result.failure_reason == "weather_context_unavailable" and not result.text


async def test_tool_round_recovery_reconstructs_brief_evidence_without_persisting_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote = "把上衣换成白色，保留鞋子"
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[_call("update_design_brief", {
            "evidence_text": quote, "goal": "白色上衣", "change_positions": [1],
        })], tokens=20),
        _reply("已保留鞋子并更换上衣。", tokens=30),
    ], seen)
    recorder = _MemoryToolRoundRecorder(crash_on_start=2)
    tool = replace(BRIEF, replay_policy="reexecute")
    captured: list[dict[str, Any]] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        captured.append(args)
        return ToolResult({"updated": True}, "已更新设计目标")

    with provider_correlation("test-execution"), provider_request_recording(recorder):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("sys", quote, [tool], execute)
        stored = next(iter(recorder.rows.values()))["assistant_message"]
        assert "evidence_text" not in json.dumps(stored, ensure_ascii=False)
        assert quote not in json.dumps(stored, ensure_ascii=False)
        recorder.crash_on_start = None
        await _llm().ask_with_tools("sys", quote, [tool], execute)

    assert captured[0]["evidence_text"] == quote
    assert captured[1]["evidence_text"] == quote
    assert captured[1]["goal"] == "白色上衣"


async def test_tool_round_recovery_fails_closed_for_non_replayable_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply(calls=[_call("write_memory", {"value": "remember this"})], tokens=10),
        _reply("done", tokens=10),
    ], seen)
    recorder = _MemoryToolRoundRecorder(crash_on_start=2)
    side_effecting = ToolSpec("write_memory", "Persist a memory", {"type": "object"})
    executions = 0

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        nonlocal executions
        executions += 1
        return ToolResult({"saved": True}, "saved")

    with provider_correlation("test-execution"), provider_request_recording(recorder):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("sys", "remember this", [side_effecting], execute)
        with pytest.raises(ToolReplayUnsafe, match="not safe to replay"):
            await _llm().ask_with_tools("sys", "remember this", [side_effecting], execute)

    assert executions == 1
    assert len(seen) == 1


async def test_final_response_checkpoint_regenerates_one_bounded_answer_after_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _reply("answer before crash", tokens=40),
        _reply("recovered final answer", tokens=30),
    ], seen)
    recorder = _MemoryToolRoundRecorder(crash_after_response_round=1)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("no tools are offered in this final-only turn")

    with provider_correlation("test-execution"), provider_request_recording(recorder):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("sys", "question", [], execute)
        recorder.crash_after_response_round = None
        answer = await _llm().ask_with_tools("sys", "question", [], execute)

    assert answer.text == "recovered final answer"
    assert answer.tokens_used == 70 and answer.rounds == 2
    assert "Finish the answer using the existing evidence" in seen[1]["messages"][0]["content"]

@pytest.mark.parametrize("args", [{"goal": "commute"}, {"goal": "commute", "evidence_text": None}])
def test_optional_design_evidence_round_trips_without_raw_quote(args: dict[str, Any]) -> None:
    checkpoint = _checkpoint_assistant_message(
        {"tool_calls": [_call("update_design_brief", args)]}, "please dress for work", {"update_design_brief"},
    )
    call = checkpoint["tool_calls"][0]
    assert "evidence_span" not in call and "replay_error" not in call
    assert _restore_tool_call(call, "please dress for work") == (
        "update_design_brief", {"goal": "commute"}, None,
    )


def test_restore_design_evidence_refuses_raw_quote() -> None:
    call = _call("update_design_brief", {"goal": "commute", "evidence_text": "untrusted text"})
    with pytest.raises(ToolReplayUnsafe, match="untrusted raw evidence"):
        _restore_tool_call(call, "untrusted text")

@pytest.mark.parametrize("recover", [False, True])
async def test_quality_execution_finishes_after_equivalent_rejection_even_on_replay(monkeypatch, recover):
    seen: list[dict[str, Any]] = []
    final = json.dumps({
        "answer": "这件外套不符合保留原单品的要求，可以再挑另一件。",
        "reply_kind": "general", "referenced_items": [],
    })
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1400),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3, 4]}, call_id="check1", prompt=1600),
        _usage_reply(name="validate_outfit", args={
            "positions": [4, 1, 3, 2], "alternative_positions": [1, 2, 3],
        }, call_id="check2", prompt=1700),
        _usage_reply(content=final, prompt=1400),
    ], seen)

    async def execute(name, args):
        if name == "update_design_brief":
            return ToolResult({"updated": True}, "")
        assert name == "validate_outfit"
        return ToolResult({"valid": False, "error": "scope conflict"}, "")

    recorder = _MemoryToolRoundRecorder(crash_after_response_round=3 if recover else None)
    policy = replace(_scheduled_policy(budget=36_000, version=QUALITY_EXECUTION_POLICY_VERSION), max_rounds=8)
    with (
        ask_execution_policy(policy), ask_candidate_fingerprint("a" * 64),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        if recover:
            with pytest.raises(ProviderRequestLedgerError):
                await _llm().ask_with_tools(
                    "User design " * 100, "Add a layer", _unified_tools(), execute, json_mode=True, max_rounds=8,
                )
            recorder.crash_after_response_round = None
        answer = await _llm().ask_with_tools(
            "User design " * 100, "Add a layer", _unified_tools(), execute, json_mode=True, max_rounds=8,
        )
    assert answer.failure_reason is None and answer.text == final
    assert len(seen) == 4 and not _offered_names(seen[-1])
    assert "same candidate was rejected" in seen[-1]["messages"][0]["content"]


async def test_quality_execution_allows_changed_candidate_after_a_rejection(monkeypatch):
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "Checked outfit.", "reply_kind": "outfit", "referenced_items": [1, 2, 4]})
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1400),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check1", prompt=1600),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 4]}, call_id="check2", prompt=1700),
        _usage_reply(content=final, prompt=1400),
    ], seen)

    async def execute(name, args):
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, "")
        return ToolResult(
            {"valid": True, "positions": args["positions"]} if 4 in args["positions"]
            else {"valid": False, "error": "scope conflict"}, "",
        )

    with (
        ask_execution_policy(_scheduled_policy(budget=36_000, version=QUALITY_EXECUTION_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        answer = await _llm().ask_with_tools(
            "User design " * 100, "Change shoes", _unified_tools(), execute, json_mode=True,
        )
    assert answer.failure_reason is None and answer.text == final
    assert len(seen) == 4 and seen[1]["max_tokens"] > 512
    assert not _offered_names(seen[-1])


async def test_quality_execution_reserves_a_final_round_when_more_tools_would_consume_it(monkeypatch):
    seen: list[dict[str, Any]] = []
    final = json.dumps({"answer": "这里先给你已有的衣物信息。", "reply_kind": "general", "referenced_items": []})
    _route(monkeypatch, [
        _usage_reply(name="search_wardrobe", call_id="read", prompt=4000),
        _usage_reply(content=final, prompt=3400),
    ], seen)

    async def execute(name, args):
        assert name == "search_wardrobe"
        return ToolResult({"items": [{"position": 1, "category": "top"}]}, "")

    with (
        ask_execution_policy(_scheduled_policy(budget=10_000, version=QUALITY_EXECUTION_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        answer = await _llm().ask_with_tools(
            "User design " * 100, "What do I own?", _unified_tools(), execute, json_mode=True,
        )
    assert answer.failure_reason is None and answer.text == final
    assert len(seen) == 2 and not _offered_names(seen[-1])

@pytest.mark.parametrize("repair_result", ["valid", "changed_selection", "malformed", "new_tool"])
async def test_narration_repair_changes_only_prose_and_preserves_the_checked_selection(monkeypatch, repair_result):
    seen: list[dict[str, Any]] = []
    original = {
        "answer": "绿色上衣配米色下装，保证舒服。",
        "reply_kind": "outfit", "referenced_items": [1, 2, 3],
        "stated_preferences": [],
    }
    repair = {
        "answer": "让[[item:1]]成为主角，和[[item:2]]形成柔和的配色。",
        "reply_kind": "outfit", "referenced_items": [1, 2, 3],
        "stated_preferences": [{"type": "color", "value": "red", "polarity": "positive"}],
    }
    if repair_result == "changed_selection":
        repair["referenced_items"] = [1, 2, 4]
    last = _usage_reply(content=json.dumps(repair), prompt=1500)
    if repair_result == "malformed":
        last = _usage_reply(content="not JSON", prompt=1500)
    if repair_result == "new_tool":
        last = _usage_reply(name="validate_outfit", args={"positions": [1, 2, 4]}, call_id="unwanted")
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1000),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=1200),
        _usage_reply(content=json.dumps(original), prompt=1400), last,
    ], seen)
    executed = []

    async def execute(name, args):
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, "")
        assert name == "validate_outfit"
        return ToolResult({
            "valid": True, "positions": args["positions"], "narration_contract": "verified_names_v1",
        }, "")

    recorder = _MemoryToolRoundRecorder()
    with (
        ask_execution_policy(_scheduled_policy(budget=36_000, version=NARRATIVE_EXECUTION_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        result = await _llm().ask_with_tools("User context", "A suitable look", _unified_tools(), execute,
                                             json_mode=True)
    expected = dict(original)
    if repair_result == "valid":
        expected["answer"] = repair["answer"]
    assert json.loads(result.text) == expected
    assert result.failure_reason is None and result.rounds == 4
    assert executed == ["update_design_brief", "validate_outfit"]
    assert not _offered_names(seen[-1])
    assert "missing_garment_markers" in seen[-1]["messages"][0]["content"]
    checkpoints = await recorder.load_tool_rounds()
    assert checkpoints[2]["assistant_message"]["narration_positions"] == [1, 2, 3]
    assert checkpoints[3]["assistant_message"]["narration_positions"] == [1, 2, 3]
    assert checkpoints[2]["assistant_message"]["content"] == ""


@pytest.mark.parametrize("mode", ["valid", "climate"])
async def test_narration_no_extra_round_for_valid_prose_or_climate_description(monkeypatch, mode):
    seen: list[dict[str, Any]] = []
    final = json.dumps({
        "answer": "选[[item:1]]来做视觉重点。" if mode == "valid" else "参考天气安排衣物。",
        "reply_kind": "outfit", "referenced_items": [1, 2, 3],
    })
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1000),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=1200),
        _usage_reply(content=final, prompt=1400),
    ], seen)

    async def execute(name, args):
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, "")
        result = {"valid": True, "positions": args["positions"]}
        if mode == "valid":
            result["narration_contract"] = "verified_names_v1"
        return ToolResult(result, "")

    with (
        ask_execution_policy(_scheduled_policy(budget=36_000, version=NARRATIVE_EXECUTION_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
    ):
        result = await _llm().ask_with_tools("User context", "A suitable look", _unified_tools(), execute,
                                             json_mode=True)
    assert json.loads(result.text) == json.loads(final)
    assert result.failure_reason is None and len(seen) == 3


async def test_narration_checkpoint_recovery_cannot_swap_verified_selection(monkeypatch):
    seen: list[dict[str, Any]] = []
    final = json.dumps({
        "answer": "搭配三个单品。", "reply_kind": "outfit", "referenced_items": [1, 2, 3],
    })
    changed = json.dumps({
        "answer": "换成[[item:4]]。", "reply_kind": "outfit", "referenced_items": [1, 2, 4],
    })
    _route(monkeypatch, [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1000),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=1200),
        _usage_reply(content=final, prompt=1400),
        _usage_reply(content=changed, prompt=1500),
    ], seen)

    async def execute(name, args):
        if name == "update_design_brief":
            return ToolResult({"updated": True}, "")
        assert name == "validate_outfit"
        return ToolResult({
            "valid": True, "positions": [1, 2, 3], "alternative": {"valid": True, "positions": [1, 2, 4]},
            "narration_contract": "verified_names_v1",
        }, "")

    recorder = _MemoryToolRoundRecorder(crash_after_response_round=3)
    with (
        ask_execution_policy(_scheduled_policy(budget=36_000, version=NARRATIVE_EXECUTION_POLICY_VERSION)),
        ask_candidate_fingerprint("a" * 64),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("User context", "A suitable look", _unified_tools(), execute, json_mode=True)
        recorder.crash_after_response_round = None
        result = await _llm().ask_with_tools("User context", "A suitable look", _unified_tools(), execute,
                                             json_mode=True)
    assert json.loads(result.text) == {"answer": "", "reply_kind": "outfit", "referenced_items": [1, 2, 3]}
    assert result.failure_reason is None and len(seen) == 4
    assert "restore verified narration" in seen[-1]["messages"][0]["content"]

def _self_correction_policy(*, budget=36_000, rounds=8):
    return replace(
        _scheduled_policy(budget=budget, version=SELF_CORRECTION_POLICY_VERSION),
        max_rounds=rounds,
    )


_UNCHECKED_LOOK = json.dumps({
    "answer": "这是我选的搭配。", "reply_kind": "outfit", "referenced_items": [1, 2, 3],
})
_CHECKED_LOOK = json.dumps({
    "answer": "让[[item:1]]成为主角。", "reply_kind": "outfit", "referenced_items": [1, 2, 3],
})


@pytest.mark.parametrize("crash_round", [None, 1, 2, 3])
async def test_self_correction_recovers_skipped_setup_without_repeating_provider_requests(monkeypatch, crash_round):
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _usage_reply(content=_UNCHECKED_LOOK, prompt=1200),
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1500),
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=1500),
        _usage_reply(content=_CHECKED_LOOK, prompt=1600),
    ], seen)
    executed = []

    async def execute(name, args):
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, "")
        assert name == "validate_outfit"
        return ToolResult({
            "valid": True, "positions": args["positions"], "narration_contract": "verified_names_v1",
        }, "")

    recorder = _MemoryToolRoundRecorder(crash_after_response_round=crash_round)
    with (
        ask_execution_policy(_self_correction_policy()), ask_candidate_fingerprint("a" * 64),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        if crash_round is not None:
            with pytest.raises(ProviderRequestLedgerError):
                await _llm().ask_with_tools("Context", "帮我搭一套", _unified_tools(), execute,
                                             json_mode=True, max_rounds=8)
            recorder.crash_after_response_round = None
        result = await _llm().ask_with_tools("Context", "帮我搭一套", _unified_tools(), execute,
                                             json_mode=True, max_rounds=8)
    assert json.loads(result.text) == json.loads(_CHECKED_LOOK)
    assert result.failure_reason is None and result.rounds == 4 and result.tokens_used == 6200
    assert len(seen) == 4
    assert seen[1]["tool_choice"] == "auto"
    assert "UNVERIFIED" in seen[1]["messages"][0]["content"]
    assert "Otherwise answer the actual question" in seen[1]["messages"][0]["content"]
    assert _offered_names(seen[1]) == _offered_names(seen[0])
    assert _offered_names(seen[2]) == {"validate_outfit"}
    assert not _offered_names(seen[3])
    assert executed[-2:] == ["update_design_brief", "validate_outfit"]
    assert executed.count("validate_outfit") == 1
    checkpoints = await recorder.load_tool_rounds()
    assert checkpoints[0]["assistant_message"]["execution_continuation"] == "setup"
    assert checkpoints[0]["assistant_message"]["content"] == ""
    assert all("execution_continuation" not in row["assistant_message"] for row in checkpoints[1:])
    assert "这是我选的搭配" not in json.dumps(
        [row["assistant_message"] for row in checkpoints], ensure_ascii=False,
    )


@pytest.mark.parametrize("stage", ["verification", "weather"])
async def test_self_correction_resumes_only_the_missing_activated_stage(monkeypatch, stage):
    seen: list[dict[str, Any]] = []
    replies = [
        _usage_reply(name="update_design_brief", call_id="setup", prompt=1200),
        _usage_reply(content=_UNCHECKED_LOOK, prompt=1300),
    ]
    if stage == "weather":
        replies.append(_usage_reply(name="get_weather", call_id="weather", prompt=1400))
    replies += [
        _usage_reply(name="validate_outfit", args={"positions": [1, 2, 3]}, call_id="check", prompt=1500),
        _usage_reply(content=_CHECKED_LOOK, prompt=1600),
    ]
    _route(monkeypatch, replies, seen)
    executed = []

    async def execute(name, args):
        executed.append(name)
        if name == "update_design_brief":
            return ToolResult({
                "updated": True, "weather_required": stage == "weather",
                "candidate_probe": {"position_sets": [[1, 2, 3]]},
            }, "")
        if name == "get_weather":
            return ToolResult({"temperature_c": 20}, "")
        return ToolResult({"valid": True, "positions": args["positions"]}, "")

    with ask_execution_policy(_self_correction_policy()), ask_candidate_fingerprint("a" * 64):
        result = await _llm().ask_with_tools("Context", "帮我搭一套", _unified_tools(), execute,
                                             json_mode=True, max_rounds=8)
    assert result.text == _CHECKED_LOOK and result.failure_reason is None
    expected = "get_weather" if stage == "weather" else "validate_outfit"
    assert _offered_names(seen[2]) == {expected}
    assert seen[2]["tool_choice"] == {"type": "function", "function": {"name": expected}}
    assert executed == (
        ["update_design_brief", "get_weather", "validate_outfit"] if stage == "weather"
        else ["update_design_brief", "validate_outfit"]
    )


@pytest.mark.parametrize("mode", ["repeat", "clarify", "budget", "rounds", "old_policy", "chat", "read_only"])
async def test_self_correction_respects_user_scope_and_execution_limits(monkeypatch, mode):
    seen: list[dict[str, Any]] = []
    general = json.dumps({"answer": "想问什么场合？", "reply_kind": "general", "referenced_items": []})
    tools = _unified_tools()
    policy = _self_correction_policy()
    replies = [_usage_reply(content=_UNCHECKED_LOOK, prompt=4000 if mode == "budget" else 1200)]
    if mode == "repeat":
        replies.append(_usage_reply(content=_UNCHECKED_LOOK, prompt=1300))
    elif mode == "clarify":
        replies.append(_usage_reply(content=general, prompt=1300))
    elif mode == "budget":
        policy = _self_correction_policy(budget=10_000)
    elif mode == "rounds":
        policy = _self_correction_policy(rounds=3)
    elif mode == "old_policy":
        policy = _scheduled_policy(budget=36_000, version=NARRATIVE_EXECUTION_POLICY_VERSION)
    elif mode == "chat":
        replies = [_usage_reply(content=general, prompt=1200)]
    elif mode == "read_only":
        tools = [replace(SEARCH, replay_policy="reexecute")]
    _route(monkeypatch, replies, seen)

    async def execute(name, args):
        raise AssertionError("No tools are needed or authorized in this test")

    with ask_execution_policy(policy), ask_candidate_fingerprint("a" * 64):
        result = await _llm().ask_with_tools("Context", "Current request", tools, execute,
                                             json_mode=True, max_rounds=8)
    assert len(seen) == (2 if mode in {"repeat", "clarify"} else 1)
    if mode in {"repeat", "budget", "rounds"}:
        assert result.failure_reason == "unverified_outfit" and result.text == "{}"
    elif mode in {"clarify", "chat"}:
        assert result.text == general and result.failure_reason is None
    else:
        # Existing domain suppression remains responsible for these routes.
        assert result.text == _UNCHECKED_LOOK
