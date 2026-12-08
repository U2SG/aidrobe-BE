import asyncio

from app.application.ports.llm_context import current_provider_correlation_id, provider_correlation
from app.infrastructure.llm.request_context import provider_request_identity


def test_qwen_correlation_header_is_limited_to_dashscope_hosts():
    with provider_correlation("durable-execution-123"):
        dashscope = provider_request_identity(
            "qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        )
        regional = provider_request_identity(
            "qwen", "https://my-workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
        )
        third_party = provider_request_identity("qwen", "https://llm.example.com/v1/chat/completions")

    assert dashscope.execution_id == "durable-execution-123"
    assert dashscope.headers == {"X-DashScope-Custom-Data": "durable-execution-123"}
    assert regional.headers == {"X-DashScope-Custom-Data": "durable-execution-123"}
    assert third_party.headers == {}


def test_openai_client_request_ids_are_unique_per_http_call():
    with provider_correlation("durable-execution-123"):
        first = provider_request_identity("openai", "https://api.openai.com/v1/responses")
        second = provider_request_identity("openai", "https://api.openai.com/v1/responses")

    assert first.execution_id == second.execution_id == "durable-execution-123"
    assert first.client_request_id and second.client_request_id
    assert first.client_request_id != second.client_request_id
    assert first.headers == {"X-Client-Request-Id": first.client_request_id}
    assert second.headers == {"X-Client-Request-Id": second.client_request_id}


def test_provider_correlation_restores_nested_context():
    assert current_provider_correlation_id() is None
    with provider_correlation("outer"):
        assert current_provider_correlation_id() == "outer"
        with provider_correlation("inner"):
            assert current_provider_correlation_id() == "inner"
        assert current_provider_correlation_id() == "outer"
    assert current_provider_correlation_id() is None


async def test_provider_correlation_isolated_between_concurrent_tasks():
    async def read(execution_id: str) -> str | None:
        with provider_correlation(execution_id):
            await asyncio.sleep(0)
            return current_provider_correlation_id()

    assert await asyncio.gather(read("exec-a"), read("exec-b")) == ["exec-a", "exec-b"]
