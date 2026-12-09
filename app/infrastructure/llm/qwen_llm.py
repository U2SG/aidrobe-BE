from collections.abc import AsyncGenerator, Sequence
from time import monotonic
from typing import Any

import httpx
import structlog

from app.application.ports.llm import (
    LlmAnswer,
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
from app.infrastructure.llm.text_stream import http_text_stream
from app.infrastructure.llm.tool_loop import _extract_total_tokens, run_ask_tool_loop

logger = structlog.get_logger(__name__)


def _thinking_off(model: str) -> dict[str, Any]:
    """Qwen3-series models think by default: a 15-character reason took 3.2 s
    (150 reasoning tokens) on qwen3.8-flash against the 3 s polish timeout,
    0.7 s with thinking off. Only sent to qwen3* so older models that don't
    know the parameter are unaffected."""
    return {"enable_thinking": False} if model.startswith("qwen3") else {}


def _provider_request_id(response: httpx.Response | None, data: Any = None) -> str | None:
    if response is not None:
        value = response.headers.get("x-request-id")
        if isinstance(value, str) and value:
            return value[:256]
    if isinstance(data, dict):
        value = data.get("request_id") or data.get("id")
        if isinstance(value, str) and value:
            return value[:256]
    return None


class QwenLlm:
    stream_available = True

    def __init__(self, settings: Settings) -> None:
        if not settings.QWEN_API_KEY:
            raise ValueError("QWEN_API_KEY is required when LLM_PROVIDER=qwen")
        self.settings = settings

    def stream_text(self, instructions: str, text: str) -> AsyncGenerator[TextChunk, None]:
        key = self.settings.QWEN_API_KEY
        if not key:
            raise ProviderStreamError
        model = self.settings.QWEN_LLM_MODEL
        identity = provider_request_identity("qwen", self.settings.QWEN_LLM_BASE_URL)
        return http_text_stream("chat", self.settings.QWEN_LLM_BASE_URL, key, {
            "model": model, "temperature": 0, "stream_options": {"include_usage": True},
            "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
            **_thinking_off(model),
        }, self.settings.LLM_ASK_TIMEOUT_SECONDS, extra_headers=identity.headers,
           provider="qwen", execution_id=identity.execution_id, model=model)

    async def polish_reason(self, prompt: str) -> str:
        payload = {
            "model": self.settings.QWEN_LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.4,
            **_thinking_off(self.settings.QWEN_LLM_MODEL),
        }
        identity = provider_request_identity("qwen", self.settings.QWEN_LLM_BASE_URL)
        headers = {"Authorization": f"Bearer {self.settings.QWEN_API_KEY}", **identity.headers}
        started = monotonic()
        response: httpx.Response | None = None
        try:
            await record_provider_request_started(
                identity.request_attempt_id, provider="qwen", model=self.settings.QWEN_LLM_MODEL,
                operation="polish_reason", client_request_id=identity.client_request_id,
            )
            async with httpx.AsyncClient(timeout=self.settings.LLM_TIMEOUT_SECONDS) as client:
                response = await client.post(self.settings.QWEN_LLM_BASE_URL, headers=headers, json=payload)
                response.raise_for_status()
            data = response.json()
            await record_provider_response_received(
                identity.request_attempt_id, provider_request_id=_provider_request_id(response, data),
                response_id=None, stored=False, http_status=response.status_code,
                tokens_used=_extract_total_tokens(data),
            )
            logger.info(
                "llm.provider_request_completed", provider="qwen", phase="polish_reason",
                execution_id=identity.execution_id, provider_request_id=_provider_request_id(response, data),
                model=self.settings.QWEN_LLM_MODEL, duration_ms=round((monotonic() - started) * 1000),
            )
            return str(data["choices"][0]["message"]["content"])
        except ProviderRequestLedgerError:
            raise
        except Exception as exc:
            await record_provider_request_failed(identity.request_attempt_id, error_type=type(exc).__name__)
            logger.warning(
                "qwen_llm_polish_failed", execution_id=identity.execution_id,
                provider_request_id=_provider_request_id(response), error_type=type(exc).__name__,
                duration_ms=round((monotonic() - started) * 1000),
            )
            raise

    async def ask(
        self, system_prompt: str, question: str, *, json_mode: bool = False
    ) -> LlmAnswer:
        if not self.settings.QWEN_API_KEY:
            return LlmAnswer(text="", tokens_used=0)

        payload: dict[str, Any] = {
            "model": self.settings.QWEN_LLM_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": question},
            ],
            # 0.4 made repeated asks over the same wardrobe nearly verbatim
            # (user report 2026-07-24); ask is a creative surface, so sample
            # warmer. polish_reason stays at 0.4 — it rewrites fixed facts.
            "temperature": 0.8,
            **_thinking_off(self.settings.QWEN_LLM_MODEL),
        }
        if json_mode:
            # OpenAI-compatible JSON mode — constrain output to a JSON object.
            payload["response_format"] = {"type": "json_object"}
        identity = provider_request_identity("qwen", self.settings.QWEN_LLM_BASE_URL)
        headers = {"Authorization": f"Bearer {self.settings.QWEN_API_KEY}", **identity.headers}
        started = monotonic()
        response: httpx.Response | None = None
        data: dict[str, Any] = {}
        try:
            await record_provider_request_started(
                identity.request_attempt_id, provider="qwen", model=self.settings.QWEN_LLM_MODEL,
                operation="ask", client_request_id=identity.client_request_id,
            )
            async with httpx.AsyncClient(
                timeout=self.settings.LLM_ASK_TIMEOUT_SECONDS
            ) as client:
                response = await client.post(
                    self.settings.QWEN_LLM_BASE_URL,
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
            data = response.json()
            tokens_used = _extract_total_tokens(data)
            await record_provider_response_received(
                identity.request_attempt_id, provider_request_id=_provider_request_id(response, data),
                response_id=None, stored=False, http_status=response.status_code, tokens_used=tokens_used,
            )
            logger.info(
                "llm.provider_request_completed", provider="qwen", phase="ask",
                execution_id=identity.execution_id, provider_request_id=_provider_request_id(response, data),
                model=self.settings.QWEN_LLM_MODEL, duration_ms=round((monotonic() - started) * 1000),
                tokens_used=tokens_used,
            )
            text = str(data["choices"][0]["message"]["content"])
            return LlmAnswer(text=text, tokens_used=tokens_used)
        except ProviderRequestLedgerError:
            raise
        except Exception as exc:
            await record_provider_request_failed(identity.request_attempt_id, error_type=type(exc).__name__)
            logger.warning(
                "qwen_llm_ask_failed", execution_id=identity.execution_id,
                provider_request_id=_provider_request_id(response, data), error_type=type(exc).__name__,
                duration_ms=round((monotonic() - started) * 1000),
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
            settings=self.settings, provider="qwen", model=self.settings.QWEN_LLM_MODEL,
            url=self.settings.QWEN_LLM_BASE_URL, api_key=self.settings.QWEN_API_KEY or "",
            logger=logger, provider_request_id=_provider_request_id,
            extra_payload=_thinking_off(self.settings.QWEN_LLM_MODEL),
            json_mode=json_mode, max_rounds=max_rounds,
        )
