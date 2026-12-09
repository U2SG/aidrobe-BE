import httpx

from app.application.ports.llm import ToolResult, ToolSpec
from app.application.ports.llm_context import provider_correlation
from app.config.settings import Settings
from app.infrastructure.llm import openai_llm as openai_module
from app.infrastructure.llm import qwen_llm as qwen_module
from app.infrastructure.llm.openai_llm import OpenAiLlm
from app.infrastructure.llm.qwen_llm import QwenLlm


async def test_qwen_tool_rounds_reuse_dashscope_business_id_and_log_request_ids(monkeypatch):
    replies = [
        {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call-1", "type": "function",
            "function": {"name": "get_weather", "arguments": "{\"day\":\"tomorrow\"}"},
        }]}}], "usage": {"total_tokens": 5}},
        {"id": "chatcmpl-final", "choices": [{"message": {"role": "assistant", "content": "穿外套"}}],
         "usage": {"total_tokens": 7}},
    ]
    seen: list[str | None] = []
    events: list[tuple[str, dict]] = []
    original_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-dashscope-custom-data"))
        index = len(seen)
        return httpx.Response(
            200, request=request, headers={"x-request-id": f"qwen-request-{index}"}, json=replies[index - 1],
        )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    monkeypatch.setattr(qwen_module.logger, "info", lambda event, **fields: events.append((event, fields)))
    llm = QwenLlm(Settings(LLM_PROVIDER="qwen", QWEN_API_KEY="k", QWEN_LLM_MODEL="qwen3.8-flash"))

    async def execute(name: str, arguments: dict) -> ToolResult:
        return ToolResult({"ok": True}, "weather checked")

    weather = ToolSpec("get_weather", "Weather", {"type": "object"})
    with provider_correlation("durable-ask-execution"):
        answer = await llm.ask_with_tools("sys", "tomorrow?", [weather], execute, max_rounds=2)

    assert answer.text == "穿外套"
    assert seen == ["durable-ask-execution", "durable-ask-execution"]
    request_logs = [fields for event, fields in events if event == "ask.tool_loop.round"]
    assert [fields["provider_request_id"] for fields in request_logs] == [
        "qwen-request-1", "qwen-request-2",
    ]
    assert {fields["execution_id"] for fields in request_logs} == {"durable-ask-execution"}


async def test_openai_uses_unique_client_ids_and_logs_provider_response_ids(monkeypatch):
    seen: list[str | None] = []
    events: list[tuple[str, dict]] = []
    original_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-client-request-id"))
        index = len(seen)
        return httpx.Response(
            200, request=request, headers={"x-request-id": f"openai-request-{index}"},
            json={"id": f"resp_{index}", "output_text": "ok", "usage": {"total_tokens": 3}},
        )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    monkeypatch.setattr(openai_module.logger, "info", lambda event, **fields: events.append((event, fields)))
    llm = OpenAiLlm(Settings(OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))

    with provider_correlation("durable-ask-execution"):
        first = await llm.ask("sys", "first")
        second = await llm.ask("sys", "second")

    assert first.text == second.text == "ok"
    assert seen[0] and seen[1] and seen[0] != seen[1]
    request_logs = [fields for event, fields in events if event == "llm.provider_request_completed"]
    assert [fields["provider_request_id"] for fields in request_logs] == [
        "openai-request-1", "openai-request-2",
    ]
    assert [fields["response_id"] for fields in request_logs] == ["resp_1", "resp_2"]
    assert [fields["client_request_id"] for fields in request_logs] == seen
    assert {fields["execution_id"] for fields in request_logs} == {"durable-ask-execution"}


async def test_qwen_connection_failure_retains_business_correlation(monkeypatch):
    seen: list[str | None] = []
    warnings: list[dict] = []
    original_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-dashscope-custom-data"))
        raise httpx.ConnectTimeout("simulated connect timeout")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    monkeypatch.setattr(qwen_module.logger, "warning", lambda event, **fields: warnings.append(fields))
    llm = QwenLlm(Settings(LLM_PROVIDER="qwen", QWEN_API_KEY="k", QWEN_LLM_MODEL="qwen3.8-flash"))

    with provider_correlation("durable-ask-timeout"):
        answer = await llm.ask("sys", "question")

    assert answer.text == ""
    assert seen == ["durable-ask-timeout"]
    assert warnings[0]["execution_id"] == "durable-ask-timeout"
    assert warnings[0]["provider_request_id"] is None
    assert warnings[0]["error_type"] == "ConnectTimeout"


async def test_openai_connection_failure_retains_per_request_support_id(monkeypatch):
    seen: list[str | None] = []
    warnings: list[dict] = []
    original_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-client-request-id"))
        raise httpx.ConnectTimeout("simulated connect timeout")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    monkeypatch.setattr(openai_module.logger, "warning", lambda event, **fields: warnings.append(fields))
    llm = OpenAiLlm(Settings(OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))

    with provider_correlation("durable-ask-timeout"):
        answer = await llm.ask("sys", "question")

    assert answer.text == ""
    assert seen[0] and warnings[0]["client_request_id"] == seen[0]
    assert warnings[0]["execution_id"] == "durable-ask-timeout"
    assert warnings[0]["provider_request_id"] is None
    assert warnings[0]["error_type"] == "ConnectTimeout"


async def test_openai_ask_explicitly_requests_stored_response(monkeypatch):
    payloads: list[dict] = []
    original_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        import json
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200, request=request, headers={"x-request-id": "req-stored"},
            json={"id": "resp_stored", "status": "completed", "store": True,
                  "output_text": "ok", "usage": {"total_tokens": 2}},
        )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    llm = OpenAiLlm(Settings(OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))

    with provider_correlation("durable-store-ask"):
        answer = await llm.ask("sys", "衣橱换季整理的第一步是什么？", json_mode=True)
        explicit = await llm.ask("sys", "Return JSON.", json_mode=True)
        plain = await llm.ask("sys", "question", json_mode=False)

    assert answer.text == explicit.text == plain.text == "ok"
    assert all(payload["store"] is True for payload in payloads)
    assert payloads[0]["text"] == {"format": {"type": "json_object"}}
    assert "json" in payloads[0]["input"].lower()
    assert payloads[0]["input"].endswith("衣橱换季整理的第一步是什么？")
    assert payloads[1]["input"] == "Return JSON."
    assert payloads[2]["input"] == "question"
    assert "text" not in payloads[2]


async def test_openai_retrieve_response_requires_exact_stored_completed_response(monkeypatch):
    seen: list[httpx.Request] = []
    original_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, request=request, headers={"x-request-id": "req-retrieve"},
            json={"id": "resp_exact", "status": "completed", "store": True,
                  "model": "gpt-5.2-2026-12-01",
                  "output_text": "recovered answer", "usage": {"total_tokens": 17}},
        )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    llm = OpenAiLlm(Settings(OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))

    with provider_correlation("durable-retrieve"):
        answer = await llm.retrieve_response("resp_exact", expected_model="gpt-5.2-2026-12-01")

    assert answer.text == "recovered answer"
    assert answer.tokens_used == 17
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v1/responses/resp_exact"
    assert seen[0].headers.get("x-client-request-id")


async def test_openai_retrieve_rejects_unstored_or_noncompleted_response(monkeypatch):
    import pytest

    from app.application.ports.llm import ProviderResponseUnavailable

    original_client = httpx.AsyncClient
    payloads = [
        {"id": "resp_exact", "status": "completed", "store": False, "output_text": "not retrievable"},
        {"id": "resp_exact", "status": "in_progress", "store": True, "output_text": ""},
        {"id": "resp_other", "status": "completed", "store": True, "output_text": "wrong id"},
        {"id": "resp_exact", "status": "completed", "store": True, "model": "gpt-5.1",
         "output_text": "wrong model"},
    ]
    for payload in payloads:
        async def handler(request: httpx.Request, current=payload) -> httpx.Response:
            return httpx.Response(200, request=request, json=current)

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
            transport=httpx.MockTransport(handler), **kwargs,
        ))
        llm = OpenAiLlm(Settings(OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))
        with pytest.raises(ProviderResponseUnavailable):
            await llm.retrieve_response("resp_exact", expected_model="gpt-5.2-2026-12-01")


async def test_openai_retrieve_retries_transient_http_failures(monkeypatch):
    import pytest

    from app.application.ports.llm import ProviderResponseRetryable

    original_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, request=request, json={"error": {"message": "temporary"}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    llm = OpenAiLlm(Settings(OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))
    with pytest.raises(ProviderResponseRetryable):
        await llm.retrieve_response("resp_exact")


async def test_openai_retrieve_treats_expired_or_policy_blocked_response_as_unavailable(monkeypatch):
    import pytest

    from app.application.ports.llm import ProviderResponseUnavailable

    original_client = httpx.AsyncClient
    for status in (403, 404):
        async def handler(request: httpx.Request, current=status) -> httpx.Response:
            return httpx.Response(
                current, request=request, json={"error": {"message": "response is unavailable"}},
            )

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
            transport=httpx.MockTransport(handler), **kwargs,
        ))
        llm = OpenAiLlm(Settings(OPENAI_API_KEY="test-key", OPENAI_LLM_MODEL="gpt-5.2"))
        with pytest.raises(ProviderResponseUnavailable):
            await llm.retrieve_response("resp_expired")
