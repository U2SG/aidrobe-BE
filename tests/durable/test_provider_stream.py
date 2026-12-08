import asyncio
import json
from contextlib import aclosing
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.narrative_stream import narrative_events, until_stopped
from app.application.durable.plugin import DomainRejected
from app.application.durable.runtime_stream import coalesced, from_batch
from app.application.ports.llm import ProviderStreamError, TextChunk
from app.application.ports.llm_context import current_provider_correlation_id, provider_correlation
from app.config.settings import get_settings
from app.infrastructure.durable.control import cancel
from app.infrastructure.durable.delivery import subscribe
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.llm import openai_llm, qwen_llm
from app.infrastructure.llm.text_stream import http_text_stream
from tests.durable.test_runtime_effects import CountingPlugin, _admit


class FakeStreamingProvider:
    """One actual token, a controllable provider stall, then repeated and overlapping chunks."""

    stream_available = True

    def __init__(self, *, fail=False, diverge=False):
        self.release = asyncio.Event()
        self.stalled = asyncio.Event()
        self.closed = asyncio.Event()
        self.second = asyncio.Event()
        self.fail = fail
        self.diverge = diverge
        self.calls = 0
        self.pulls = 0
        self.approved = ""
        self.correlation_ids = []

    async def stream_text(self, instructions, text):
        self.calls += 1
        self.correlation_ids.append(current_provider_correlation_id())
        self.approved = text
        try:
            self.pulls += 1
            yield TextChunk(0, text[:1])
            self.stalled.set()
            await self.release.wait()
            if self.fail:
                raise ProviderStreamError
            self.pulls += 1
            self.second.set()
            yield TextChunk(0, text[:1])  # exact duplicate offset
            self.pulls += 1
            yield TextChunk(0, "bad" if self.diverge else text[:2])
            self.pulls += 1
            yield TextChunk(2, text[2:])
            yield TextChunk(len(text), "", total_tokens=11)
        finally:
            self.closed.set()


async def test_timer_backpressure_duplicate_overlap_and_concurrency_limit():
    provider = FakeStreamingProvider()
    waiting = FakeStreamingProvider()
    slots = asyncio.Semaphore(1)
    first = coalesced(narrative_events("a", "零零壹", 0, provider, slots))
    second = narrative_events("b", "零零壹", 0, waiting, slots)
    async with aclosing(first), aclosing(second), asyncio.timeout(5):
        output = await anext(first)
        assert provider.stalled.is_set() and output == {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a", "delta": "零"}
        blocked = asyncio.create_task(anext(second))
        try:
            await asyncio.sleep(0)
            assert waiting.calls == 0
            provider.release.set()
            await provider.second.wait()
            # A duplicate has no downstream event; the one outstanding read
            # can advance to the next valid chunk, never drain the whole stream.
            assert provider.pulls <= 3
            rest = [event async for event in first]
            assert "".join(event["delta"] for event in rest[:-1]) == "零壹"
            assert rest[-1] == {"type": "TEXT_MESSAGE_END", "messageId": "a"}
            assert (await blocked)["messageId"] == "b"
            assert waiting.calls == 1
        finally:
            blocked.cancel()
            await asyncio.gather(blocked, return_exceptions=True)
    assert waiting.closed.is_set() and provider.closed.is_set()


@pytest.mark.parametrize("kind", [
    "TEXT_MESSAGE_END", "TEXT_MESSAGE_START", "TOOL_CALL_START", "STEP_FINISHED",
    "RUN_ERROR", "RUN_FINISHED", "SUBAGENT_STARTED",
])
async def test_queued_content_flushes_before_semantic_boundary(kind):
    content = {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a", "delta": "x"}
    boundary = {"type": kind}
    output = [event async for event in coalesced(from_batch([content, content, boundary, content]))]
    assert output == [dict(content, delta="xx"), boundary, content]


@pytest.mark.parametrize("failure", ["provider", "cancel", "mismatch"])
async def test_prefix_flushed_before_error_and_idle_provider_cancel(failure):
    provider = FakeStreamingProvider(fail=failure == "provider", diverge=failure == "mismatch")
    stop_requested = asyncio.Event()

    async def stop():
        await stop_requested.wait()
        return "cancelled"

    source = narrative_events("msg", "verified", 0, provider, asyncio.Semaphore(1))
    stream = coalesced(until_stopped(source, stop))
    async with aclosing(stream), asyncio.timeout(5):
        first = asyncio.create_task(anext(stream))
        await provider.stalled.wait()
        if failure == "cancel":
            stop_requested.set()
        else:
            provider.release.set()
        assert (await first)["delta"] == "v"
        if failure == "provider":
            with pytest.raises(ProviderStreamError):
                await anext(stream)
        else:
            with pytest.raises(DomainRejected, match="cancelled" if failure == "cancel" else "narrative_mismatch"):
                await anext(stream)
        assert provider.closed.is_set()


class FragmentedWire(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        for index in range(0, len(self.body), 3):
            yield self.body[index:index + 3]


@pytest.mark.parametrize("protocol", ["responses", "chat"])
@pytest.mark.parametrize("truncated", [False, True])
async def test_real_http_adapters_decode_fragmented_sse_using_configured_model(monkeypatch, protocol, truncated):
    settings = SimpleNamespace(
        OPENAI_API_KEY="test", QWEN_API_KEY="test", OPENAI_LLM_MODEL="test-model", QWEN_LLM_MODEL="test-model",
        LLM_ASK_TIMEOUT_SECONDS=2, LLM_TIMEOUT_SECONDS=2,
        QWEN_LLM_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
    )
    module = openai_llm if protocol == "responses" else qwen_llm
    provider = openai_llm.OpenAiLlm(settings) if protocol == "responses" else qwen_llm.QwenLlm(settings)
    if protocol == "responses":
        content = {"type": "response.output_text.delta", "delta": "中", "sequence_number": 2}
        frames = [content, content, {"type": "response.output_text.delta", "delta": "文", "sequence_number": 3}]
        terminal = [{"type": "response.completed", "response": {"status": "completed"}}]
    else:
        frames = [{"choices": [{"index": 0, "delta": {"content": char}, "finish_reason": None}]} for char in "中文"]
        terminal = [{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, "[DONE]"]

    def respond(request):
        assert str(request.url) == (
            openai_llm.OpenAiLlm.RESPONSES_URL if protocol == "responses" else settings.QWEN_LLM_BASE_URL
        )
        data = json.loads(request.content)
        assert data["stream"] is True and data["model"] == "test-model"
        if protocol == "responses":
            assert request.headers.get("x-client-request-id")
        else:
            assert request.headers.get("x-dashscope-custom-data") == "durable-stream-execution"
        body = b": keepalive\r\n\r\n"
        for frame in frames + ([] if truncated else terminal):
            encoded = frame.encode() if isinstance(frame, str) else json.dumps(frame, ensure_ascii=False).encode()
            body += b"data: " + encoded + b"\r\n\r\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=FragmentedWire(body))

    def fixture_transport(*args, **kwargs):
        return http_text_stream(*args, transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(module, "http_text_stream", fixture_transport)
    with provider_correlation("durable-stream-execution"):
        async with aclosing(provider.stream_text("approved text only", "中文")) as chunks:
            assert await anext(chunks) == TextChunk(0, "中")
            assert await anext(chunks) == TextChunk(1, "文")
            with pytest.raises(ProviderStreamError if truncated else StopAsyncIteration):
                await anext(chunks)


@pytest.mark.parametrize("finish", ["disconnect", "worker_loss", "cancel", "provider_error", "mismatch"])
async def test_streaming_activity_replays_verified_prefix_and_settles_once(postgres_url, finish):
    # One pooled DB connection also exercises stream reads while the provider
    # is idle: any open transaction held across its wait would block cancel/replay.
    pg = create_async_engine(postgres_url, pool_size=1, max_overflow=0)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    plugin = CountingPlugin()
    provider = FakeStreamingProvider(fail=finish == "provider_error", diverge=finish == "mismatch")
    activities = RuntimeActivities(factory, plugin, narrative_llm=lambda: provider)
    env = ActivityEnvironment()
    writing = None
    try:
        async with asyncio.timeout(15):
            ref = await _admit(factory)
            owner = UUID(ref.tenant_id)
            assert await env.run(activities.prepare, ref) == "ready"
            assert provider.calls == 0 and await env.run(activities.decide, ref) == "committed"
            writing = asyncio.create_task(env.run(activities.narrate, ref))
            await provider.stalled.wait()
            async with aclosing(subscribe(factory, None, owner, ref.thread_id, 0)) as reader:
                while True:
                    event = await anext(reader)
                    if event.payload["type"] == "TEXT_MESSAGE_CONTENT":
                        cursor = event.seq_id
                        prefix = event.payload["delta"]
                        break
            # Closing the event subscription leaves the provider running.
            assert not writing.done() and not provider.closed.is_set()
            if finish == "worker_loss":
                writing.cancel()
                await asyncio.gather(writing, return_exceptions=True)
                assert provider.closed.is_set()
                # Fresh Activity invocation; only the durable offset is reused.
                result = await env.run(activities.narrate, ref)
            elif finish == "cancel":
                async with activities.transaction(ref) as db:
                    await cancel(db, owner, ref.run_id)
                result = await writing
            else:
                provider.release.set()
                result = await writing
            expected = {"cancel": "cancelled", "provider_error": "narrative_provider_error",
                        "mismatch": "narrative_mismatch"}.get(finish, "committed")
            assert result == expected
            assert await env.run(activities.settle, ref, result) == (
                "completed" if expected == "committed" else "cancelled" if finish == "cancel" else "failed"
            )
            assert plugin.invocations == provider.calls == 1 and provider.closed.is_set()
            async with activities.transaction(ref) as db:
                execution_id = await db.scalar(text("""
                    SELECT tool_execution_id FROM agent_tool_executions
                    WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask' AND tool_call_id='ask'
                """), {"tenant": owner, "run": ref.run_id})
            assert provider.correlation_ids == [str(execution_id)]
            async with aclosing(subscribe(factory, None, owner, ref.thread_id, cursor)) as reader:
                tail = []
                async for event in reader:
                    tail.append(event.payload)
                    if event.payload["type"] in {"RUN_ERROR", "RUN_FINISHED"}:
                        break
            assert sum(e["type"] == "TEXT_MESSAGE_END" for e in tail) == 1
            published = prefix + "".join(e["delta"] for e in tail if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert published == (provider.approved if expected == "committed" else provider.approved[:1])
            async with activities.transaction(ref) as db:
                progress = (await db.execute(text("""
                    SELECT applied_chars,finished FROM agent_narratives WHERE tenant_id=:tenant AND run_id=:run
                """), {"tenant": owner, "run": ref.run_id})).one()
                assert progress == (len(published), expected == "committed")
                cost = (await db.execute(text("""
                    SELECT status,cost_tokens FROM async_jobs WHERE user_id=:owner AND job_type='llm_ask'
                """), {"owner": owner})).one()
                if finish == "disconnect":
                    assert cost == ("succeeded", 11)
                else:
                    assert cost.status == "failed" and cost.cost_tokens > 0
                assert not await db.scalar(text("""
                    SELECT 1 FROM agent_event_log l LEFT JOIN agent_event_outbox o USING (tenant_id,thread_id,seq_id)
                    WHERE l.tenant_id=:tenant AND l.run_id=:run AND o.seq_id IS NULL LIMIT 1
                """), {"tenant": owner, "run": ref.run_id})
    finally:
        provider.release.set()
        if writing is not None:
            writing.cancel()
            await asyncio.gather(writing, return_exceptions=True)
        await pg.dispose()


@pytest.mark.parametrize("configuration", ["exhausted", "missing", "disabled"])
async def test_config_or_quota_fallback_keeps_the_committed_text(postgres_url, monkeypatch, configuration):
    monkeypatch.setattr(get_settings(), "ENABLE_COST_GUARD", True)
    monkeypatch.setattr(get_settings(), "LLM_DAILY_TOKEN_LIMIT", 0 if configuration == "exhausted" else 50000)
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    provider = FakeStreamingProvider()
    def resolve():
        if configuration == "missing":
            raise ValueError("provider not configured on replacement worker")
        if configuration == "disabled":
            provider.stream_available = False
        return provider

    activities = RuntimeActivities(factory, CountingPlugin(), narrative_llm=resolve)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(activities.prepare, ref) == "ready"
        assert await env.run(activities.decide, ref) == "committed"
        assert await env.run(activities.narrate, ref) == "committed" and provider.calls == 0
        async with activities.transaction(ref) as db:
            assert not await db.scalar(text("""
                SELECT 1 FROM async_jobs WHERE user_id=:owner AND job_type='llm_ask' LIMIT 1
            """), {"owner": UUID(ref.tenant_id)})
    finally:
        await pg.dispose()
