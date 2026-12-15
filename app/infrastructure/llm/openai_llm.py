from collections.abc import AsyncGenerator, Sequence
from time import monotonic
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from app.application.ports.llm import (
    LlmAnswer,
    ProviderResponseRetryable,
    ProviderResponseUnavailable,
    ProviderStreamError,
    TextChunk,
    ToolAskAnswer,
    ToolExecutor,
    ToolSpec,
)
from app.application.ports.llm_context import (
    ProviderRequestLedgerError,
    record_provider_request_failed,
    record_provider_request_started,
    record_provider_response_received,
)
from app.config.settings import Settings
from app.infrastructure.llm.request_context import provider_request_identity
from app.infrastructure.llm.responses_round import ResponsesRoundCodec
from app.infrastructure.llm.text_stream import http_text_stream
from app.infrastructure.llm.tool_loop import run_ask_tool_loop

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

    def __init__(self, settings: Settings, *, model: str | None = None) -> None:
        self.settings = settings
        self.api_key = settings.OPENAI_API_KEY
        self.model = model or settings.OPENAI_LLM_MODEL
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

        input_text = question
        if json_mode and "json" not in question.lower():
            # The Responses API rejects json_object mode unless the input
            # itself contains the literal word "json" (instructions alone
            # do not satisfy this validation).
            input_text = f"Please answer the following request in json format:\n{question}"
        payload: dict[str, Any] = {
            "model": self.model,
            "instructions": system_prompt,
            "input": input_text,
        }
        if json_mode:
            # Responses API JSON mode — hard-constrain the output to an object
            # so structured parsing isn't at the mercy of prompt adherence.
            payload["text"] = {"format": {"type": "json_object"}}
        # Durable Ask relies on retrieving this response after a worker crash.
        # An organization-level Zero Data Retention policy can still override it.
        payload["store"] = True
        identity = provider_request_identity("openai", self.RESPONSES_URL)
        headers = {"Authorization": f"Bearer {self.api_key}", **identity.headers}
        started = monotonic()
        response: httpx.Response | None = None
        try:
            await record_provider_request_started(
                identity.request_attempt_id, provider="openai", model=self.model, operation="ask",
                client_request_id=identity.client_request_id,
            )
            async with httpx.AsyncClient(timeout=self.ask_timeout_seconds) as client:
                response = await client.post(self.RESPONSES_URL, headers=headers, json=payload)
                response.raise_for_status()
            data = response.json()
            tokens_used = _extract_total_tokens(data)
            response_id = data.get("id") if isinstance(data.get("id"), str) else None
            response_model = data.get("model") if isinstance(data.get("model"), str) else None
            await record_provider_response_received(
                identity.request_attempt_id, provider_request_id=response.headers.get("x-request-id"),
                response_id=response_id, response_model=response_model, stored=data.get("store") is True,
                http_status=response.status_code, tokens_used=tokens_used,
            )
            logger.info(
                "llm.provider_request_completed", provider="openai", phase="ask",
                execution_id=identity.execution_id, client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id"), response_id=response_id,
                stored=data.get("store") is True, model=self.model, response_model=response_model,
                duration_ms=round((monotonic() - started) * 1000), tokens_used=tokens_used,
            )
            return LlmAnswer(text=_extract_output_text(data).strip(), tokens_used=tokens_used)
        except ProviderRequestLedgerError:
            raise
        except Exception as exc:
            await record_provider_request_failed(identity.request_attempt_id, error_type=type(exc).__name__)
            logger.warning(
                "openai_llm_ask_failed", execution_id=identity.execution_id,
                client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id") if response is not None else None,
                error_type=type(exc).__name__, duration_ms=round((monotonic() - started) * 1000),
            )
            return LlmAnswer(text="", tokens_used=0)

    async def ask_with_tools(
        self,
        system_prompt: str,
        question: str,
        tools: Sequence[ToolSpec],
        execute: ToolExecutor,
        *,
        json_mode: bool = False,
        max_rounds: int = 5,
    ) -> ToolAskAnswer:
        return await run_ask_tool_loop(
            system_prompt, question, tools, execute,
            settings=self.settings, provider="openai", model=self.model,
            url=self.RESPONSES_URL, api_key=self.api_key or "",
            logger=logger, provider_request_id=_provider_request_id,
            extra_payload={}, codec=ResponsesRoundCodec(),
            json_mode=json_mode, max_rounds=max_rounds,
        )

    async def retrieve_response(
        self, response_id: str, *, expected_model: str | None = None,
    ) -> LlmAnswer:
        """Retrieve one previously stored, completed Responses API result.

        This is read-only. It never creates a replacement model request and
        accepts only the exact response ID recorded by the Durable request ledger.
        """
        if not self.api_key or not response_id or len(response_id) > 256:
            raise ProviderResponseUnavailable("credentials_or_response_id_unavailable")
        identity = provider_request_identity("openai", self.RESPONSES_URL)
        headers = {"Authorization": f"Bearer {self.api_key}", **identity.headers}
        started = monotonic()
        response: httpx.Response | None = None
        try:
            async with httpx.AsyncClient(timeout=self.ask_timeout_seconds) as client:
                response = await client.get(
                    f"{self.RESPONSES_URL}/{quote(response_id, safe='')}", headers=headers,
                )
                response.raise_for_status()
            data = response.json()
            if (data.get("id") != response_id or data.get("status") != "completed"
                    or data.get("store") is not True
                    or (expected_model is not None and data.get("model") != expected_model)):
                raise ProviderResponseUnavailable("response_identity_or_storage_mismatch")
            answer_text = _extract_output_text(data).strip()
            if not answer_text:
                raise ProviderResponseUnavailable("response_has_no_text_output")
            tokens_used = _extract_total_tokens(data)
            logger.info(
                "llm.provider_response_retrieved", provider="openai", execution_id=identity.execution_id,
                client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id"), response_id=response_id,
                model=data.get("model"), duration_ms=round((monotonic() - started) * 1000),
                tokens_used=tokens_used,
            )
            return LlmAnswer(text=answer_text, tokens_used=tokens_used)
        except (ProviderResponseUnavailable, ProviderResponseRetryable):
            raise
        except httpx.HTTPStatusError as exc:
            error_type = f"http_{exc.response.status_code}"
            logger.warning(
                "llm.provider_response_retrieve_failed", execution_id=identity.execution_id,
                client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id") if response is not None else None,
                response_id=response_id, error_type=error_type,
                duration_ms=round((monotonic() - started) * 1000),
            )
            if exc.response.status_code == 429 or exc.response.status_code >= 500:
                raise ProviderResponseRetryable(error_type) from exc
            raise ProviderResponseUnavailable(error_type) from exc
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            error_type = type(exc).__name__
            logger.warning(
                "llm.provider_response_retrieve_failed", execution_id=identity.execution_id,
                client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id") if response is not None else None,
                response_id=response_id, error_type=error_type,
                duration_ms=round((monotonic() - started) * 1000),
            )
            raise ProviderResponseRetryable(error_type) from exc
        except Exception as exc:
            logger.warning(
                "llm.provider_response_retrieve_failed", execution_id=identity.execution_id,
                client_request_id=identity.client_request_id,
                provider_request_id=response.headers.get("x-request-id") if response is not None else None,
                response_id=response_id, error_type=type(exc).__name__,
                duration_ms=round((monotonic() - started) * 1000),
            )
            raise ProviderResponseUnavailable(type(exc).__name__) from exc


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


def _provider_request_id(response: httpx.Response | None, data: Any = None) -> str | None:
    return response.headers.get("x-request-id") if response is not None else None
