import asyncio

import pytest

from app.application.durable.runtime_stream import coalesced, from_batch


def token(message, delta):
    return {"type": "TEXT_MESSAGE_CONTENT", "messageId": message, "delta": delta}


async def test_continuous_tokens_and_boundaries():
    async def stream():
        for i in range(12):
            yield token("a", str(i))
            await asyncio.sleep(0.02)
        yield token("b", "other")
        yield {"type": "TEXT_MESSAGE_END", "messageId": "b"}

    events = [event async for event in coalesced(stream())]
    fragments = [event["delta"] for event in events if event["messageId"] == "a"]
    assert "".join(fragments) == "".join(map(str, range(12)))
    assert 1 < len(fragments) < 12
    assert events[-2:] == [token("b", "other"), {"type": "TEXT_MESSAGE_END", "messageId": "b"}]


async def test_stalled_provider_does_not_hold_first_fragment_until_next_token():
    release = asyncio.Event()

    async def stream():
        yield token("msg", "中")
        await release.wait()
        yield token("msg", "文")

    output = coalesced(stream(), text_ms=50)
    try:
        assert await asyncio.wait_for(anext(output), 1) == token("msg", "中")
        release.set()
        assert [event async for event in output] == [token("msg", "文")]
    finally:
        release.set()
        await output.aclose()


async def test_attributed_tokens_merge_only_within_the_same_subagent_and_message():
    a = token("message", "a") | {"subagentRunId": "a"}
    b = token("message", "b") | {"subagentRunId": "b"}
    step = {"type": "STEP_STARTED", "stepName": "verify"}
    events = [a, a, b, step, b, b]
    assert [e async for e in coalesced(from_batch(events))] == [
        dict(a, delta="aa"), b, step, dict(b, delta="bb"),
    ]


async def test_progress_preserves_transitions_and_coalesces_same_stage():
    def snapshot(stage):
        return {"type": "ACTIVITY_SNAPSHOT", "activityType": "import", "messageId": "job",
                "content": {"stage": stage, "progress": 0}}

    def delta(value):
        return {"type": "ACTIVITY_DELTA", "activityType": "import", "messageId": "job",
                "patch": [{"op": "replace", "path": "/progress", "value": value}]}

    events = [snapshot("queued"), delta(1), delta(2), snapshot("processing"), delta(10), delta(30)]
    assert [e async for e in coalesced(from_batch(events))] == [snapshot("queued"), snapshot("processing"), delta(30)]
    with pytest.raises(ValueError):
        await anext(coalesced(from_batch([]), text_ms=101))

