"""Native Responses tool calling shares the existing stylist policy."""

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest

from app.application.ports.llm import ToolCallingLlm, ToolResult, ToolSpec
from app.application.ports.llm_context import (
    SELF_CORRECTION_POLICY_VERSION,
    AskExecutionPolicy,
    ProviderRequestLedgerError,
    ask_candidate_fingerprint,
    ask_execution_policy,
    provider_correlation,
    provider_request_recording,
)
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


class _MemoryResponsesRoundRecorder:
    def __init__(self) -> None:
        self.start_count = 0
        self.rows: dict[str, dict[str, Any]] = {}

    async def started(
        self, request_attempt_id, *, provider, model, operation, client_request_id,
    ) -> None:
        self.start_count += 1
        if self.start_count == 2:
            raise RuntimeError("simulated worker interruption before next Responses request")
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
        self.rows[str(request_attempt_id)].update({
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


async def test_responses_round_recovers_from_durable_tool_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _response("resp_1", _call(SEARCH.name, "call_1", '{"category":"shoes"}')),
        _response("resp_2", _message(FINAL)),
    ], seen)
    recorder = _MemoryResponsesRoundRecorder()
    search = ToolSpec(
        SEARCH.name, SEARCH.description, SEARCH.parameters, replay_policy="reexecute",
    )
    executed: list[dict[str, Any]] = []

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        assert name == SEARCH.name
        executed.append(args)
        return ToolResult({"items": [{"position": 2}]}, "searched")

    llm = _llm()
    with provider_correlation("test-execution"), provider_request_recording(recorder):
        with pytest.raises(ProviderRequestLedgerError):
            await llm.ask_with_tools("sys", "换一双鞋", [search], execute, json_mode=True)
        assert len(recorder.rows) == 1
        first_row = next(iter(recorder.rows.values()))
        assert first_row["round_status"] == "tools_completed"
        assert first_row["response_id"] == "resp_1"

        answer = await llm.ask_with_tools("sys", "换一双鞋", [search], execute, json_mode=True)

    assert answer.text == FINAL
    assert answer.rounds == 2 and answer.tokens_used == 30
    assert executed == [{"category": "shoes"}, {"category": "shoes"}]
    assert len(seen) == 2
    assert seen[1]["previous_response_id"] == "resp_1"
    assert seen[1]["input"][0]["type"] == "function_call_output"
    assert seen[1]["input"][0]["call_id"] == "call_1"
    assert json.loads(seen[1]["input"][0]["output"]) == {"items": [{"position": 2}]}
    assert seen[1]["input"][1]["role"] == "developer"

async def test_native_responses_recovers_unfinished_outfit_with_same_response_chain(monkeypatch):
    seen: list[dict[str, Any]] = []
    _route(monkeypatch, [
        _response("resp_1", _message(FINAL)),
        _response("resp_2", _call(BRIEF.name, "setup")),
        _response("resp_3", _call(VERIFY.name, "verify", '{"positions":[1,2,3]}')),
        _response("resp_4", _message(FINAL)),
    ], seen)
    tools = [
        replace(BRIEF, setup_optional=True, replay_policy="reexecute"),
        replace(SEARCH, replay_policy="reexecute"),
        replace(VERIFY, replay_policy="reexecute"),
    ]
    policy = AskExecutionPolicy(
        provider="openai", model="gpt-5.2", route_mode="static", route_reason="test",
        complexity_score=1, max_rounds=8, max_total_tokens=36000,
        max_output_tokens_per_round=4096, timeout_seconds=30,
        policy_version=SELF_CORRECTION_POLICY_VERSION,
    )
    recorder = _MemoryResponsesRoundRecorder()
    executed = []

    async def execute(name, args):
        executed.append(name)
        if name == BRIEF.name:
            return ToolResult({"updated": True, "candidate_probe": {"position_sets": [[1, 2, 3]]}}, "")
        assert name == VERIFY.name
        return ToolResult({"valid": True, "positions": args["positions"]}, "")

    with (
        ask_execution_policy(policy), ask_candidate_fingerprint("a" * 64),
        provider_correlation("test-execution"), provider_request_recording(recorder),
    ):
        with pytest.raises(ProviderRequestLedgerError):
            await _llm().ask_with_tools("sys", "搭配一套", tools, execute, json_mode=True, max_rounds=8)
        rows = await recorder.load_tool_rounds()
        assert rows[0]["assistant_message"]["execution_continuation"] == "setup"
        result = await _llm().ask_with_tools("sys", "搭配一套", tools, execute, json_mode=True, max_rounds=8)
    assert result.text == FINAL and result.failure_reason is None and result.tokens_used == 60
    assert executed == [BRIEF.name, VERIFY.name]
    assert [req.get("previous_response_id") for req in seen] == [None, "resp_1", "resp_2", "resp_3"]
    assert "UNVERIFIED" in seen[1]["instructions"]
    assert seen[1]["tool_choice"] == "auto"
    assert all(part.get("type") != "function_call_output" for part in seen[1]["input"])
    assert seen[2]["input"][0]["call_id"] == "setup"
    assert seen[3]["input"][0]["call_id"] == "verify"
