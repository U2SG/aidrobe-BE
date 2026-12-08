from collections.abc import AsyncGenerator
from time import monotonic
from typing import Any

import httpx
import structlog

from app.application.ports.llm import LlmAnswer, ProviderStreamError, TextChunk
from app.config.settings import Settings
from app.infrastructure.llm.request_context import provider_request_identity
from app.infrastructure.llm.text_stream import http_text_stream

logger = structlog.get_logger(__name__)


class NoOpLlm:
    """Template fallback LLM implementation (LLM_PROVIDER=none)."""

    async def polish_reason(self, prompt: str) -> str:
        return ""

    async def ask(
        self, system_prompt: str, question: str, *, json_mode: bool = False
    ) -> LlmAnswer:
        # No provider configured — empty text signals the caller to 503.
        return LlmAnswer(text="", tokens_used=0)


class OpenAiLlm:
    """OpenAI-backed reason polisher using the Responses API."""

    RESPONSES_URL = "https://api.openai.com/v1/responses"

    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.OPENAI_API_KEY
        self.model = settings.OPENAI_LLM_MODEL
        self.timeout_seconds = settings.LLM_TIMEOUT_SECONDS
        # Ask carries a much larger prompt than polish_reason — give it room.
        self.ask_timeout_seconds = settings.LLM_ASK_TIMEOUT_SECONDS

    @property
    def stream_available(self) -> bool:
        return bool(self.api_key)

    def stream_text(self, instructions: str, text: str) -> AsyncGenerator[TextChunk, None]:
        if not self.api_key:
            raise ProviderStreamError
        identity = provider_request_identity("openai", self.RESPONSES_URL)
        return http_text_stream(
            "responses", self.RESPONSES_URL, self.api_key,
            {"model": self.model, "instructions": instructions, "input": text, "store": False},
            self.ask_timeout_seconds, extra_headers=identity.headers, provider="openai",
            execution_id=identity.execution_id, model=self.model,
        )

    async def polish_reason(self, prompt: str) -> str:
        if not self.api_key:
            return ""

        payload = {
            "model": self.model,
            "instructions": "Rewrite the recommendation reason in concise, natural Chinese. Return only the reason.",
            "input": prompt,
        }
        identity = provider_request_identity("openai", self.RESPONSES_URL)
        headers = {"Authorization": f"Bearer {self.api_key}", **identity.headers}
        started = monotonic()
        response: httpx.Response | None = None
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(self.RESPONSES_URL, headers=headers, json=payload)
                response.raise_for_status()
            data = response.json()
            logger.info(
                "llm.provider_request_completed", provider="openai", phase="polish_reason",
                execution_id=identity.execution_id, client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id"), response_id=data.get("id"),
                model=self.model, duration_ms=round((monotonic() - started) * 1000),
            )
            return _extract_output_text(data).strip()
        except Exception as exc:
            logger.warning(
                "openai_llm_polish_failed", execution_id=identity.execution_id,
                client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id") if response is not None else None,
                error_type=type(exc).__name__, duration_ms=round((monotonic() - started) * 1000),
            )
            return ""

    async def ask(
        self, system_prompt: str, question: str, *, json_mode: bool = False
    ) -> LlmAnswer:
        if not self.api_key:
            return LlmAnswer(text="", tokens_used=0)

        payload: dict[str, Any] = {
            "model": self.model,
            "instructions": system_prompt,
            "input": question,
        }
        if json_mode:
            # Responses API JSON mode — hard-constrain the output to an object
            # so structured parsing isn't at the mercy of prompt adherence.
            payload["text"] = {"format": {"type": "json_object"}}
        identity = provider_request_identity("openai", self.RESPONSES_URL)
        headers = {"Authorization": f"Bearer {self.api_key}", **identity.headers}
        started = monotonic()
        response: httpx.Response | None = None
        try:
            async with httpx.AsyncClient(timeout=self.ask_timeout_seconds) as client:
                response = await client.post(self.RESPONSES_URL, headers=headers, json=payload)
                response.raise_for_status()
            data = response.json()
            tokens_used = _extract_total_tokens(data)
            logger.info(
                "llm.provider_request_completed", provider="openai", phase="ask",
                execution_id=identity.execution_id, client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id"), response_id=data.get("id"),
                model=self.model, duration_ms=round((monotonic() - started) * 1000), tokens_used=tokens_used,
            )
            return LlmAnswer(text=_extract_output_text(data).strip(), tokens_used=tokens_used)
        except Exception as exc:
            logger.warning(
                "openai_llm_ask_failed", execution_id=identity.execution_id,
                client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id") if response is not None else None,
                error_type=type(exc).__name__, duration_ms=round((monotonic() - started) * 1000),
            )
            return LlmAnswer(text="", tokens_used=0)


def _extract_output_text(data: dict[str, Any]) -> str:
    output_text = data.get("output_text")
    if isinstance(output_text, str):
        return output_text

    chunks: list[str] = []
    output = data.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for content_item in content:
                if isinstance(content_item, dict) and isinstance(content_item.get("text"), str):
                    chunks.append(content_item["text"])
    return "".join(chunks)


def _extract_total_tokens(data: dict[str, Any]) -> int:
    usage = data.get("usage")
    if isinstance(usage, dict):
        total = usage.get("total_tokens")
        if isinstance(total, int):
            return total
    return 0
