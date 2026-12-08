import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Sequence
from time import monotonic
from typing import Any, NoReturn

import httpx
import structlog

from app.application.ports.llm import (
    LlmAnswer,
    ProviderStreamError,
    TextChunk,
    ToolAskAnswer,
    ToolExecutor,
    ToolResult,
    ToolSpec,
    ToolTrace,
    ToolUse,
)
from app.application.ports.llm_context import (
    ProviderRequestLedgerError,
    current_provider_correlation_id,
    record_provider_request_failed,
    record_provider_request_started,
    record_provider_response_received,
)
from app.config.settings import Settings
from app.infrastructure.llm.request_context import ProviderRequestIdentity, provider_request_identity
from app.infrastructure.llm.text_stream import http_text_stream

logger = structlog.get_logger(__name__)
_MAX_TOOL_CALLS_PER_ROUND = 4
_MAX_TRACE_TEXT = 12_000
_READ_ONLY_EVIDENCE_TOOLS = frozenset({"search_wardrobe", "get_weather"})


def _trace_payload(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {"value": value}
    try:
        encoded = json.dumps(payload, ensure_ascii=False, default=str, allow_nan=False)
    except ValueError:
        return {"error": "tool payload is not finite JSON"}
    if len(encoded) > _MAX_TRACE_TEXT:
        return {"truncated": True, "preview": encoded[:_MAX_TRACE_TEXT]}
    return dict(json.loads(encoded))


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"Invalid JSON constant: {value}")


_FINAL_JSON_REPAIR = (
    "\nYour final response did not match the required JSON envelope. "
    "Return exactly one valid JSON object, no Markdown, comments or tool calls. "
    "Include answer (a non-empty string), reply_kind and referenced_items (an integer array). "
    "Follow the original request and full response contract; use only the already supplied "
    "wardrobe positions and tool evidence. Do not invent references or change verified outfits. "
    "Use general with an empty array if you cannot verify a recommendation."
)


def _valid_ask_envelope(raw: str) -> str | None:
    """Accept a complete JSON envelope, optionally wrapped in one exact code fence.

    Shape checking only: the domain still validates ownership, wearability,
    exact reference positions and any complete outfit approval.
    """
    candidate = raw.strip()
    lines = candidate.splitlines()
    fence = "```"
    if len(lines) >= 3 and lines[0].strip().lower() in {fence + "json", fence} and lines[-1].strip() == fence:
        candidate = "\n".join(lines[1:-1])
    try:
        data = json.loads(candidate, parse_constant=_reject_json_constant)
    except (TypeError, ValueError):
        return None
    if (not isinstance(data, dict) or not isinstance(data.get("answer"), str)
            or not data["answer"].strip() or not isinstance(data.get("referenced_items"), list)
            or any(type(position) is not int for position in data["referenced_items"])
            or data.get("reply_kind") not in ("general", "item_advice", "outfit")):
        return None
    return candidate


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
        """OpenAI-compatible tool loop. The model may call tools for up to
        `max_rounds - 1` rounds, with one repair round for a rejected design.
        The final round sets tool_choice=none. A malformed Ask JSON envelope
        may get one tools-disabled repair only within the remaining round budget
        and deadline. After design verification the final reply has its own deadline."""
        if not self.settings.QWEN_API_KEY:
            return ToolAskAnswer(text="", tokens_used=0)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": question},
        ]
        tool_defs: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {"name": t.name, "description": t.description, "parameters": dict(t.parameters)},
            }
            for t in tools
        ]
        setup_tool = next((tool.name for tool in tools if tool.stage == "setup"), None)
        max_successful_calls = {
            tool.name: tool.max_successful_calls for tool in tools
            if tool.max_successful_calls is not None
        }
        successful_calls: dict[str, int] = {}
        verification_tool = next((tool.name for tool in tools if tool.stage == "verification"), None)
        outfit_check = next((tool.name for tool in tools if tool.name == "validate_outfit"), None)
        evidence_tools = {tool.name for tool in tools if tool.stage is None} & _READ_ONLY_EVIDENCE_TOOLS
        tool_timeout = self.settings.ASK_TOOL_TOTAL_TIMEOUT_SECONDS
        if verification_tool is not None:
            tool_timeout += self.settings.LLM_ASK_TIMEOUT_SECONDS
        setup_done = setup_tool is None
        verified = False
        auth_headers = {"Authorization": f"Bearer {self.settings.QWEN_API_KEY}"}
        used: list[ToolUse] = []
        trace: list[ToolTrace] = []
        tokens = 0
        rounds = 0
        round_limit = max_rounds
        phase = "provider"
        evidence_seen: set[tuple[str, bytes]] = set()
        read_calls = 0
        cache_hits = 0
        no_progress_stop = False
        last_check_only = False
        repair_used = False
        unavailable_calls = 0
        unavailable_only_rounds = 0
        final_repair_attempted = False
        invalid_final_count = 0
        prompt_tokens_total = 0
        completion_tokens_total = 0
        provider_usage_missing = 0
        call_limit_rejections = 0
        response: httpx.Response | None = None
        identity: ProviderRequestIdentity | None = None
        try:
            async with (
                asyncio.timeout(tool_timeout) as deadline,
                httpx.AsyncClient(timeout=self.settings.LLM_ASK_TIMEOUT_SECONDS) as client,
            ):
                while True:
                    rounds += 1
                    available_defs = [
                        tool for tool in tool_defs
                        if (tool["function"]["name"] not in max_successful_calls
                            or successful_calls.get(tool["function"]["name"], 0)
                            < max_successful_calls[tool["function"]["name"]])
                    ]
                    final = rounds >= round_limit or not available_defs or verified or final_repair_attempted
                    if verified and not final_repair_attempted:
                        deadline.reschedule(asyncio.get_running_loop().time() + self.settings.LLM_ASK_TIMEOUT_SECONDS)
                    required_tool = None
                    if not final:
                        if not setup_done:
                            required_tool = setup_tool
                        elif rounds == round_limit - 1:
                            required_tool = verification_tool or (outfit_check if last_check_only else None)
                    payload: dict[str, Any] = {
                        "model": self.settings.QWEN_LLM_MODEL,
                        "messages": messages,
                        "temperature": 0.0 if final_repair_attempted else (0.2 if verified else 0.8),
                        **_thinking_off(self.settings.QWEN_LLM_MODEL),
                    }
                    offered = (
                        [tool for tool in available_defs if tool["function"]["name"] == required_tool]
                        if required_tool is not None else available_defs
                    )
                    offered_names = {tool["function"]["name"] for tool in offered}
                    if tool_defs:
                        payload["tools"] = offered
                        if final:
                            payload["tool_choice"] = "none"
                        elif required_tool is not None and required_tool == verification_tool:
                            payload["tool_choice"] = {"type": "function", "function": {"name": required_tool}}
                        else:
                            payload["tool_choice"] = "auto"
                    if json_mode:
                        payload["response_format"] = {"type": "json_object"}
                    identity = provider_request_identity("qwen", self.settings.QWEN_LLM_BASE_URL)
                    request_started = monotonic()
                    await record_provider_request_started(
                        identity.request_attempt_id, provider="qwen", model=self.settings.QWEN_LLM_MODEL,
                        operation="tool_round", client_request_id=identity.client_request_id,
                    )
                    response = await client.post(
                        self.settings.QWEN_LLM_BASE_URL, headers={**auth_headers, **identity.headers}, json=payload,
                    )
                    response.raise_for_status()
                    data = response.json()
                    usage_total, usage_prompt, usage_completion = _extract_usage(data)
                    await record_provider_response_received(
                        identity.request_attempt_id, provider_request_id=_provider_request_id(response, data),
                        response_id=None, stored=False, http_status=response.status_code, tokens_used=usage_total,
                    )
                    tokens += _extract_total_tokens(data)
                    prompt_tokens_total += usage_prompt
                    completion_tokens_total += usage_completion
                    provider_usage_missing += int(usage_total == 0 and usage_prompt == 0 and usage_completion == 0)
                    logger.info(
                        "ask.tool_loop.round",
                        round=rounds,
                        prompt_tokens=usage_prompt,
                        completion_tokens=usage_completion,
                        total_tokens=usage_total,
                        execution_id=identity.execution_id,
                        provider_request_id=_provider_request_id(response, data),
                        duration_ms=round((monotonic() - request_started) * 1000),
                        tools_offered=[tool["function"]["name"] for tool in offered],
                        final=final,
                    )
                    message = data["choices"][0]["message"]
                    calls = message.get("tool_calls") or []
                    if final or not calls:
                        raw = str(message.get("content") or "")
                        if not json_mode:
                            return ToolAskAnswer(text=raw, tokens_used=tokens, used=used,
                                                 rounds=rounds, tool_trace=trace)
                        envelope = _valid_ask_envelope(raw) if not calls else None
                        if envelope is not None:
                            return ToolAskAnswer(text=envelope, tokens_used=tokens, used=used,
                                                 rounds=rounds, tool_trace=trace)
                        invalid_final_count += 1
                        if not final_repair_attempted and setup_done and rounds < round_limit:
                            # Reuse the original question and evidence. This is a single
                            # bounded formatting repair within the same Run/deadline,
                            # never a tool replay or a new business admission.
                            final_repair_attempted = True
                            messages[0] = {"role": "system", "content": system_prompt + _FINAL_JSON_REPAIR}
                            continue
                        # Nonempty invalid sentinel reaches the existing domain
                        # suppression path without triggering a second fallback ask.
                        return ToolAskAnswer(text="{}", tokens_used=tokens, used=used,
                                             rounds=rounds, tool_trace=trace, failure_reason="invalid_output")
                    calls = calls[:_MAX_TOOL_CALLS_PER_ROUND]
                    messages.append(
                        {"role": "assistant", "content": message.get("content") or "", "tool_calls": calls}
                    )
                    validation_failed = False
                    only_successful_reads = bool(calls)
                    only_unavailable = bool(calls)
                    new_evidence = False
                    for call in calls:
                        function = call.get("function") or {}
                        name = str(function.get("name") or "")
                        limit = max_successful_calls.get(name)
                        limit_reached = limit is not None and successful_calls.get(name, 0) >= limit
                        unavailable = name not in offered_names or limit_reached
                        only_unavailable &= unavailable
                        unavailable_calls += int(unavailable)
                        call_limit_rejections += int(limit_reached)
                        started = monotonic()
                        result = ToolResult({"error": "tool execution interrupted"}, "")
                        try:
                            arguments = json.loads(
                                function.get("arguments") or "{}", parse_constant=_reject_json_constant,
                            )
                        except (TypeError, ValueError):
                            arguments = None
                        try:
                            if not isinstance(arguments, dict):
                                result = ToolResult({"error": "tool arguments must be a JSON object"}, "")
                            elif limit_reached:
                                result = ToolResult(
                                    {"error": "tool_call_limit_reached",
                                     "message": "This evidence has already been retrieved for the current Ask. "
                                                "Use the existing result; do not request it again."},
                                    "",
                                )
                            elif unavailable:
                                result = ToolResult({"error": "tool_not_available"}, "")
                            else:
                                phase = "tool"
                                result = await execute(name, arguments)
                        finally:
                            content = _trace_payload(result.content)
                            failed = bool(content.get("error")) or (
                                isinstance(result.content, dict) and result.content.get("valid") is False
                            )
                            trace.append(ToolTrace(
                                tool=name[:80], arguments=_trace_payload(arguments), result=content,
                                status="error" if failed else "success",
                                duration_ms=max(0, round((monotonic() - started) * 1000)),
                            ))
                        if not failed:
                            successful_calls[name] = successful_calls.get(name, 0) + 1
                        if not failed and isinstance(result.content, dict):
                            if name == setup_tool and result.content.get("updated") is True:
                                setup_done = True
                                verified = False
                                evidence_seen.clear()
                            elif name == verification_tool and result.content.get("valid") is True:
                                verified = True
                        elif name == verification_tool and isinstance(result.content, dict):
                            validation_failed |= result.content.get("valid") is False
                        if name in evidence_tools:
                            read_calls += 1
                            cache_hits += int(result.cache_hit)
                        if name in evidence_tools and not failed:
                            # Hash complete successful results, not truncated traces or
                            # provider call IDs. Different filters can yield the same evidence.
                            evidence = json.dumps(result.content, ensure_ascii=False, default=str,
                                                  allow_nan=False, sort_keys=True, separators=(",", ":"))
                            fingerprint = (name, hashlib.sha256(evidence.encode()).digest())
                            new_evidence |= fingerprint not in evidence_seen
                            evidence_seen.add(fingerprint)
                        else:
                            only_successful_reads = False
                        if result.summary and not failed:
                            use = ToolUse(tool=name, summary=result.summary)
                            if not result.cache_hit or use not in used:
                                used.append(use)
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.get("id", ""),
                                "content": json.dumps(result.content, ensure_ascii=False, default=str, allow_nan=False),
                            }
                        )
                        phase = "provider"
                    unavailable_only_rounds = unavailable_only_rounds + 1 if only_unavailable else 0
                    if (unavailable_only_rounds >= 2 and setup_done
                            and verification_tool is None and outfit_check is None):
                        # A provider ignoring the advertised capability set must
                        # not spend the rest of the turn retrying impossible calls.
                        round_limit = min(round_limit, rounds + 1)
                    if (validation_failed and verification_tool is not None and not verified
                            and rounds == round_limit - 1 and not repair_used):
                        # A rejected mandatory verification still gets its original
                        # one bounded repair opportunity after shortening the read loop.
                        round_limit += 1
                        repair_used = True
                    if only_successful_reads and not new_evidence and setup_done and not verified:
                        # The model got valid replies but learned nothing new. Reserve
                        # one check (mandatory for designs, optional otherwise) if
                        # budget remains, then finish without tools. Domain validation
                        # still suppresses any unverified complete outfit.
                        no_progress_stop = True
                        if (verification_tool or outfit_check) and rounds + 1 < round_limit:
                            last_check_only = True
                            round_limit = min(round_limit, rounds + 2)
                        else:
                            round_limit = min(round_limit, rounds + 1)
        except ProviderRequestLedgerError:
            raise
        except Exception as exc:
            if phase == "provider" and identity is not None:
                await record_provider_request_failed(identity.request_attempt_id, error_type=type(exc).__name__)
            logger.warning(
                "qwen_llm_ask_with_tools_failed", error_type=type(exc).__name__, rounds=rounds,
                execution_id=current_provider_correlation_id(),
                provider_request_id=_provider_request_id(response) if phase == "provider" else None,
            )
            reason = "provider_error" if phase == "provider" else "tool_error"
            if isinstance(exc, TimeoutError):
                reason = "deadline_exceeded"
            elif isinstance(exc, httpx.TimeoutException):
                reason = "provider_timeout" if phase == "provider" else "tool_timeout"
            return ToolAskAnswer(
                text="{}" if final_repair_attempted else "", tokens_used=tokens, used=used,
                rounds=rounds, tool_trace=trace, failure_reason=reason,
            )
        finally:
            # Counters only: no user content, filter values, provider payloads or credentials.
            logger.info("ask.tool_loop.evidence", rounds=rounds, read_calls=read_calls,
                        cache_hits=cache_hits, unique_evidence=len(evidence_seen),
                        stopped_for_no_progress=no_progress_stop, unavailable_calls=unavailable_calls,
                        provider_tokens=tokens, prompt_tokens=prompt_tokens_total,
                        completion_tokens=completion_tokens_total, provider_usage_missing=provider_usage_missing,
                        call_limit_rejections=call_limit_rejections, invalid_final_count=invalid_final_count,
                        final_repair_attempted=final_repair_attempted)


def _extract_usage(data: dict[str, Any]) -> tuple[int, int, int]:
    """Return provider-reported (total, prompt, completion) token counts."""
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0

    def count(key: str) -> int:
        value = usage.get(key)
        return value if type(value) is int and value >= 0 else 0

    prompt = count("prompt_tokens")
    completion = count("completion_tokens")
    total = count("total_tokens") or prompt + completion
    return total, prompt, completion


def _extract_total_tokens(data: dict[str, Any]) -> int:
    return _extract_usage(data)[0]
