"""Coalesce one ordered Thread/Run producer, preserving every semantic boundary."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator
from typing import Any

_TEXT_FIELDS = {"type", "messageId", "delta", "subagentRunId"}


async def coalesced(
    source: AsyncIterable[dict[str, Any]], *, text_ms: int = 50, progress_ms: int = 500,
) -> AsyncGenerator[dict[str, Any], None]:
    if not 50 <= text_ms <= 100 or not 250 <= progress_ms <= 1000:
        raise ValueError("invalid durable coalescing window")
    loop = asyncio.get_running_loop()
    # One pending increment at a time preserves the order when event families,
    # message identity or attribution interleave.
    pending: dict[str, Any] | None = None
    deadline = 0.0
    last_progress: dict[tuple[str, str, str], tuple[str, Any, float]] = {}
    incoming: asyncio.Future[dict[str, Any]] | None = None
    iterator = aiter(source)
    try:
        while True:
            if incoming is None:
                incoming = asyncio.ensure_future(anext(iterator))
            if pending is not None:
                remaining = deadline - loop.time()
                if remaining <= 0 or not (await asyncio.wait({incoming}, timeout=remaining))[0]:
                    if pending["type"] == "ACTIVITY_DELTA":
                        key = (pending["messageId"], pending["activityType"], pending.get("subagentRunId", ""))
                        stage, _, _ = last_progress[key]
                        last_progress[key] = (stage, pending["patch"][0]["value"], loop.time())
                    yield pending
                    pending = None
                    continue
            try:
                event = await incoming
            except StopAsyncIteration:
                if pending is not None:
                    yield pending
                break
            except Exception:
                if pending is not None:
                    yield pending
                raise
            incoming = None
            kind = event["type"]
            if (kind == "TEXT_MESSAGE_CONTENT" and pending is not None
                    and pending["type"] == kind
                    and pending.get("subagentRunId") == event.get("subagentRunId")
                    and pending["messageId"] == event["messageId"]
                    and set(event) <= _TEXT_FIELDS and set(event) == set(pending)
                    and len(pending["delta"]) + len(event["delta"]) < 16384):
                pending["delta"] += event["delta"]
                continue
            if kind == "ACTIVITY_SNAPSHOT":
                key = (event["messageId"], event["activityType"], event.get("subagentRunId", ""))
                stage = event["content"].get("stage", "")
                if pending is not None and pending["type"] == "ACTIVITY_DELTA" and (
                    pending["messageId"], pending["activityType"], pending.get("subagentRunId", "")
                ) == key:
                    pending = None
                last_progress[key] = (stage, event["content"].get("progress"), loop.time())
            if kind == "ACTIVITY_DELTA":
                key = (event["messageId"], event["activityType"], event.get("subagentRunId", ""))
                patch = event["patch"]
                # Only the known in-stage progress field may be coalesced.
                # Every other patch, including a stage transition, is a boundary.
                if (key in last_progress and len(patch) == 1 and patch[0].get("op") == "replace"
                        and patch[0].get("path") == "/progress"):
                    stage, previous, last_sent = last_progress[key]
                    same = (pending is not None and pending["type"] == kind
                            and (pending["messageId"], pending["activityType"],
                                 pending.get("subagentRunId", "")) == key)
                    if same or pending is None:
                        if patch[0]["value"] == previous:
                            pending = None
                        else:
                            pending = event
                            deadline = last_sent + progress_ms / 1000
                        continue
            if pending is not None:
                if pending["type"] == "ACTIVITY_DELTA":
                    key = (pending["messageId"], pending["activityType"], pending.get("subagentRunId", ""))
                    stage, _, _ = last_progress[key]
                    last_progress[key] = (stage, pending["patch"][0]["value"], loop.time())
                yield pending
                pending = None
            if kind == "TEXT_MESSAGE_CONTENT" and set(event) <= _TEXT_FIELDS:
                pending = dict(event)
                deadline = loop.time() + text_ms / 1000
            else:
                yield event
    finally:
        if incoming is not None:
            incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()


async def from_batch(events: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    for event in events:
        yield event

