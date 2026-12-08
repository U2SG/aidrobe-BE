"""Streaming decoders for the two HTTP APIs already used by the Ask adapters."""

import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from time import monotonic
from typing import Any, Literal

import httpx
import structlog

from app.application.ports.llm import ProviderStreamError, TextChunk

logger = structlog.get_logger(__name__)
_MAX_EVENT = 256 * 1024


async def _data(response: httpx.Response) -> AsyncGenerator[bytes, None]:
    # No read-ahead queue or fixed HTTP read size: either would hide a slow
    # sink or hold the first SSE frame until an unrelated network read.
    line = bytearray()
    data = bytearray()
    async for block in response.aiter_bytes():
        pieces = block.split(b"\n")
        for index, piece in enumerate(pieces):
            if len(line) + len(piece) > _MAX_EVENT:
                raise ProviderStreamError
            line.extend(piece)
            if index == len(pieces) - 1:
                continue
            field = bytes(line).removesuffix(b"\r")
            line.clear()
            if not field:
                if data:
                    yield bytes(data[:-1])
                    data.clear()
            elif field.startswith(b"data:"):
                value = field[5:].removeprefix(b" ")
                if len(data) + len(value) + 1 > _MAX_EVENT:
                    raise ProviderStreamError
                data.extend(value + b"\n")


async def http_text_stream(
    protocol: Literal["responses", "chat"], url: str, api_key: str, payload: dict[str, Any],
    timeout: float, *, transport: httpx.AsyncBaseTransport | None = None,
    extra_headers: Mapping[str, str] | None = None, provider: str | None = None,
    execution_id: str | None = None, model: str | None = None,
) -> AsyncGenerator[TextChunk, None]:
    """No reconnect/re-POST. A transport failure cannot prove billing did not occur."""
    offset = 0
    highest_sequence = -1
    stopped = False
    started = monotonic()
    provider_request_id: str | None = None
    headers = {
        "Accept": "text/event-stream", "Authorization": f"Bearer {api_key}", **dict(extra_headers or {}),
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, transport=transport) as client, client.stream(
            "POST", url, headers=headers, json={**payload, "stream": True},
        ) as response:
            provider_request_id = response.headers.get("x-request-id")
            logger.info(
                "llm.provider_stream_response", provider=provider or protocol, execution_id=execution_id,
                provider_request_id=provider_request_id,
                client_request_id=headers.get("X-Client-Request-Id"), model=model,
                status_code=response.status_code, duration_ms=round((monotonic() - started) * 1000),
            )
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";")[0].strip().lower() != "text/event-stream":
                raise ProviderStreamError
            async with aclosing(_data(response)) as frames:
                async for frame in frames:
                    if frame == b"[DONE]" and protocol == "chat":
                        if stopped:
                            return
                        raise ProviderStreamError
                    event = json.loads(frame)
                    if not isinstance(event, dict) or "error" in event:
                        raise ProviderStreamError
                    if protocol == "responses":
                        kind = event["type"]
                        seq = event.get("sequence_number")
                        if seq is not None:
                            if type(seq) is not int or seq < 0:
                                raise ProviderStreamError
                            if seq <= highest_sequence:
                                continue
                            highest_sequence = seq
                        if kind == "response.completed" and event["response"]["status"] == "completed":
                            usage = event["response"].get("usage") or {}
                            total = usage.get("total_tokens")
                            if type(total) is int and total > 0:
                                yield TextChunk(offset, "", total)
                            return
                        if kind in {"response.failed", "response.incomplete", "error", "response.refusal.delta"}:
                            raise ProviderStreamError
                        if kind != "response.output_text.delta":
                            continue
                        delta = event["delta"]
                    else:
                        choices = event["choices"]
                        if not choices:  # optional usage trailer
                            usage = event.get("usage") or {}
                            total = usage.get("total_tokens")
                            if type(total) is int and total > 0:
                                yield TextChunk(offset, "", total)
                            continue
                        choice = choices[0]
                        if len(choices) != 1 or choice["index"] != 0 or stopped:
                            raise ProviderStreamError
                        delta = choice["delta"].get("content")
                        reason = choice.get("finish_reason")
                        if reason not in {None, "stop"}:
                            raise ProviderStreamError
                        stopped = reason == "stop"
                        if delta is None:
                            continue
                    if not isinstance(delta, str):
                        raise ProviderStreamError
                    if delta:
                        yield TextChunk(offset, delta)
                        offset += len(delta)
    except ProviderStreamError:
        logger.warning(
            "llm.provider_stream_failed", provider=provider or protocol, execution_id=execution_id,
            provider_request_id=provider_request_id, client_request_id=headers.get("X-Client-Request-Id"),
            error_type="provider_stream_error", duration_ms=round((monotonic() - started) * 1000),
        )
        raise
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        logger.warning(
            "llm.provider_stream_failed", provider=provider or protocol, execution_id=execution_id,
            provider_request_id=provider_request_id, client_request_id=headers.get("X-Client-Request-Id"),
            error_type=type(exc).__name__, duration_ms=round((monotonic() - started) * 1000),
        )
        raise ProviderStreamError from exc
    # EOF alone is not a provider completion indication.
    logger.warning(
        "llm.provider_stream_failed", provider=provider or protocol, execution_id=execution_id,
        provider_request_id=provider_request_id, client_request_id=headers.get("X-Client-Request-Id"),
        error_type="unexpected_eof", duration_ms=round((monotonic() - started) * 1000),
    )
    raise ProviderStreamError
