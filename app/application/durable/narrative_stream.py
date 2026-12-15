"""Track B accepts only prefixes of the narration derived from the verified decision."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from app.application.durable.plugin import DomainRejected
from app.application.ports.llm import ProviderStreamError, StreamingLlm

_INSTRUCTIONS = (
    "Return the supplied verified text verbatim, with identical punctuation and whitespace. "
    "Do not add, translate, explain or format anything."
)


@dataclass
class NarrativeUsage:
    total_tokens: int | None = None


def estimated_tokens(approved: str) -> int:
    # Admission estimate includes both prompt and echoed output, plus message framing.
    return len(_INSTRUCTIONS.encode()) + 2 * len(approved.encode()) + 32


async def narrative_events(
    message: str, approved: str, offset: int, provider: StreamingLlm | None, slots: asyncio.Semaphore,
    usage: NarrativeUsage | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    if not 0 <= offset <= len(approved):
        raise DomainRejected("checkpoint_corrupt")
    if provider is None:
        if offset < len(approved):
            yield {"type": "TEXT_MESSAGE_CONTENT", "messageId": message, "delta": approved[offset:]}
    else:
        if offset:
            # The caller must never re-dispatch a paid request to repair a partial response.
            raise DomainRejected("checkpoint_corrupt")
        async with slots, aclosing(provider.stream_text(_INSTRUCTIONS, approved)) as chunks:
            async for chunk in chunks:
                end = chunk.offset + len(chunk.text)
                if chunk.offset < 0 or chunk.offset > offset or approved[chunk.offset:end] != chunk.text:
                    raise DomainRejected("narrative_mismatch")
                if usage is not None and chunk.total_tokens is not None:
                    usage.total_tokens = chunk.total_tokens
                if end > offset:
                    delta = chunk.text[offset - chunk.offset:]
                    yield {"type": "TEXT_MESSAGE_CONTENT", "messageId": message, "delta": delta}
                    offset = end
            if offset != len(approved):
                raise ProviderStreamError
    yield {"type": "TEXT_MESSAGE_END", "messageId": message}


async def until_stopped(
    source: AsyncGenerator[dict[str, Any], None], wait_stop: Callable[[], Awaitable[str]],
) -> AsyncGenerator[dict[str, Any], None]:
    # The DB control signal belongs to this Run. A subscription has no access
    # to it. Interrupt a stalled HTTP read (or semaphore acquisition) on cancel.
    stop = asyncio.ensure_future(wait_stop())
    read: asyncio.Future[dict[str, Any]] | None = None
    try:
        async with aclosing(source):
            try:
                while not stop.done():
                    read = asyncio.ensure_future(anext(source))
                    await asyncio.wait({read, stop}, return_when=asyncio.FIRST_COMPLETED)
                    if read.done():
                        try:
                            event = read.result()
                        except StopAsyncIteration:
                            return
                        if event["type"] != "TEXT_MESSAGE_END" or not stop.done():
                            yield event
                raise DomainRejected(stop.result())
            finally:
                if read is not None:
                    read.cancel()
                    await asyncio.gather(read, return_exceptions=True)
    finally:
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
