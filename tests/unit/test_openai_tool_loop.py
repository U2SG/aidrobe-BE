"""Native Responses tool calling shares the existing stylist policy."""

import json
from typing import Any

import httpx
import pytest

from app.application.ports.llm import ToolCallingLlm, ToolResult, ToolSpec
from app.config.settings import Settings
from app.infrastructure.llm.openai_llm import OpenAiLlm

BRIEF = ToolSpec("update_design_brief", "Update design", {"type": "object"}, stage="setup")
SEARCH = ToolSpec("search_wardrobe", "Search wardrobe", {"type": "object"})
VERIFY = ToolSpec("validate_outfit", "Verify outfit", {"type": "object"}, stage="verification")
FINAL = json.dumps({"answer": "保留白色上衣，搭配牛仔裤和鞋。", "reply_kind": "outfit",
                    "referenced_items": [1, 2, 3]}, ensure_ascii=False)


def _call(name: str, call_id: str, arguments: str = "{}") -> dict[str, Any]:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}


def _response(response_id: str, *items: dict[str, Any]) -> dict[str, Any]:
    return {"id": response_id, "status": "completed", "store": True, "model": "gpt-5.2",
            "output": list(items), "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}


def _message(answer: str) -> dict[str, Any]:
    return {"type": "message", "content": [{"type": "output_text", "text": answer}]}


def _route(monkeypatch: pytest.MonkeyPatch, responses: list[dict[str, Any]], seen: list[dict[str, Any]]) -> None:
    original = httpx.AsyncClient

    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/responses"
        seen.append(json.loads(request.content))
        return httpx.Response(200, request=request, headers={"x-request-id": f"req-{len(seen)}"},
                              json=responses.pop(0))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(
        transport=httpx.MockTransport(handle), **kw,
    ))


def _llm() -> OpenAiLlm:
    return OpenAiLlm(Settings(LLM_PROVIDER="openai", OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))


async def test_native_responses_designer_rounds_keep_verified_outfit(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _response("resp_1", {"type": "reasoning", "id": "rs_1"}, _call(BRIEF.name, "call_1")),
        _response("resp_2", _call(SEARCH.name, "call_2")),
        _response("resp_3", _call(VERIFY.name, "call_3", '{"positions":[1,2,3]}')),
        _response("resp_4", _message(FINAL)),
    ], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        if name == BRIEF.name:
            return ToolResult({"updated": True}, "saved")
        if name == VERIFY.name:
            assert args == {"positions": [1, 2, 3]}
            return ToolResult({"valid": True, "positions": [1, 2, 3]}, "verified")
        return ToolResult({"items": [{"position": 1}]}, "searched")

    llm = _llm()
    assert isinstance(llm, ToolCallingLlm)
    result = await llm.ask_with_tools("Design session: current constraints", "把下装换成牛仔裤", [
        BRIEF, SEARCH, VERIFY,
    ], execute, json_mode=True, max_rounds=4)

    assert result.text == FINAL and result.failure_reason is None
    assert result.tokens_used == 60 and result.rounds == 4
    assert executed == [BRIEF.name, SEARCH.name, VERIFY.name]
    assert [entry.status for entry in result.tool_trace] == ["success"] * 3
    assert [x.get("previous_response_id") for x in seen] == [None, "resp_1", "resp_2", "resp_3"]
    assert [tool["name"] for tool in seen[0]["tools"]] == [BRIEF.name]
    assert seen[0]["tools"][0]["strict"] is False
    assert seen[0]["parallel_tool_calls"] is False
    assert "json" in seen[0]["input"][0]["content"].lower()
    assert "把下装换成牛仔裤" in seen[0]["input"][0]["content"]
    assert seen[0]["max_output_tokens"] == 2048
    assert seen[2]["tool_choice"] == {"type": "function", "name": VERIFY.name}
    assert "tools" not in seen[3]
    assert all(x["store"] is True for x in seen)
    for index, request in enumerate(seen[1:], 1):
        assert request["input"][0]["type"] == "function_call_output"
        assert request["input"][0]["call_id"] == f"call_{index}"
        assert "json" in request["input"][-1]["content"].lower()
        assert request["text"] == {"format": {"type": "json_object"}}


async def test_repeated_call_id_is_not_executed_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _response("resp_1", _call(SEARCH.name, "same")),
        _response("resp_2", _call(SEARCH.name, "same")),
    ], seen)
    executed: list[str] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        executed.append(name)
        return ToolResult({"items": []}, "")

    result = await _llm().ask_with_tools("sys", "question", [SEARCH], execute, json_mode=True)
    assert executed == [SEARCH.name]
    assert result.failure_reason == "provider_error"
    assert result.tokens_used == 30
    assert len(seen) == 2


async def test_unoffered_function_never_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    final = '{"answer":"请确认场合","reply_kind":"general","referenced_items":[]}'
    _route(monkeypatch, [
        _response("resp_1", _call("unknown", "call_bad")),
        _response("resp_2", _message(final)),
    ], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("Unadvertised tool executed")

    result = await _llm().ask_with_tools("sys", "question", [SEARCH], execute, json_mode=True)
    assert result.text == final
    assert result.tool_trace[0].status == "error"
    assert json.loads(seen[1]["input"][0]["output"]) == {"error": "tool_not_available"}


async def test_responses_json_repair_keeps_chain_and_has_no_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    final = '{"answer":"请确认场合","reply_kind":"general","referenced_items":[]}'
    _route(monkeypatch, [_response("resp_1", _message("invalid")), _response("resp_2", _message(final))], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("Formatting repair invoked a tool")

    result = await _llm().ask_with_tools("sys", "question", [SEARCH], execute, json_mode=True)
    assert result.text == final and result.rounds == 2
    assert seen[1]["previous_response_id"] == "resp_1"
    assert "tools" not in seen[1]
    assert "final response did not match" in seen[1]["instructions"]


async def test_unstored_tool_response_cannot_dispatch_or_continue(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    reply = _response("resp_1", _call(SEARCH.name, "call_1"))
    reply["store"] = False
    _route(monkeypatch, [reply], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("Unrecoverable chain must not dispatch local tools")

    result = await _llm().ask_with_tools("sys", "question", [SEARCH], execute, json_mode=True)
    assert result.failure_reason == "provider_error"
    assert result.tokens_used == 15 and len(seen) == 1

async def test_provider_refusal_is_not_repaired_or_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _response("resp_1", {"type": "message", "content": [{"type": "refusal", "refusal": "declined"}]}),
    ], seen)

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("Refusal must not invoke tools")

    result = await _llm().ask_with_tools("sys", "question", [SEARCH], execute, json_mode=True)
    assert result.text == "{}"
    assert result.failure_reason == "provider_error"
    assert result.tokens_used == 15 and len(seen) == 1
