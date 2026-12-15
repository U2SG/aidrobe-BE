"""Deterministic, versioned provider and resource policy for one Durable Ask Run."""

import json
from typing import Any

from app.application.ports.llm_context import NARRATIVE_EXECUTION_POLICY_VERSION, AskExecutionPolicy
from app.config.settings import Settings


def ask_complexity_score(question: str, preconditions: list[dict[str, Any]]) -> int:
    text = question.casefold()
    score = int(len(question) >= 160) + int(len(question) >= 360)
    groups = (
        ("constraints", ("同时", "兼顾", "保留", "不要", "避免", "除了", "但是", "while", "except", "avoid")),
        ("context", ("旅行", "出差", "天气", "温度", "季节", "tomorrow", "travel", "weather", "season")),
        ("occasion", ("通勤", "面试", "婚礼", "正式", "场合", "dress code", "formal", "interview", "wedding")),
        ("design", ("整套", "整体", "全身", "多套", "重新设计", "full outfit", "redesign", "multiple looks")),
        ("adaptation", (
            "穿着反馈", "上次", "以前", "我的偏好", "不舒服",
            "wear feedback", "previously", "my preferences",
        )),
    )
    score += sum(any(marker in text for marker in markers) for _, markers in groups)
    if any(entry.get("aggregate_type") == "ask_conversation" for entry in preconditions):
        score += 1
    if any(marker in text for marker in ("只换", "仅换", "只调整", "only replace", "just change")):
        score -= 1
    return max(0, min(8, score))


def choose_ask_execution_policy(
    question: str, preconditions: list[dict[str, Any]], settings: Settings,
) -> AskExecutionPolicy | None:
    """Choose once at admission; the returned snapshot is persisted for retries."""
    if settings.LLM_PROVIDER not in {"qwen", "openai"}:
        return None
    qwen_available = bool(settings.QWEN_API_KEY)
    openai_available = bool(settings.OPENAI_API_KEY)
    score = ask_complexity_score(question, preconditions)
    mode = settings.LLM_ROUTING_MODE
    if mode == "cost_first":
        provider = "qwen" if qwen_available else ("openai" if openai_available else settings.LLM_PROVIDER)
        reason = "lowest_cost_available" if qwen_available else "openai_fallback_no_qwen_key"
    elif mode == "quality_first":
        if score >= settings.LLM_ROUTING_COMPLEXITY_THRESHOLD and openai_available:
            provider, reason = "openai", "complex_task_quality_route"
        elif qwen_available:
            provider, reason = "qwen", "simple_task_latency_route"
        else:
            provider, reason = settings.LLM_PROVIDER, "configured_provider_fallback"
    else:
        provider, reason = settings.LLM_PROVIDER, "static_provider"
    if provider == "qwen":
        model = settings.QWEN_LLM_MODEL
        available = qwen_available
    else:
        model = settings.OPENAI_LLM_MODEL
        available = openai_available
    if not available:
        if mode == "static":
            return None
        alternate = "openai" if provider == "qwen" else "qwen"
        alternate_available = openai_available if alternate == "openai" else qwen_available
        if not alternate_available:
            return None
        provider = alternate
        model = settings.OPENAI_LLM_MODEL if alternate == "openai" else settings.QWEN_LLM_MODEL
        reason = "configured_provider_key_unavailable"
    # Budget is headroom, not a token target. Never silently expand a
    # guarded environment's configured spending limits. All values are pinned.
    unlimited_dev = settings.APP_ENV == "dev" and settings.LLM_ASK_UNLIMITED_DEV
    ceiling = settings.ASK_DURABLE_MAX_TOTAL_TOKENS
    if ceiling is None:
        ceiling = (
            max(64_000, settings.ASK_TOOL_MAX_TOTAL_TOKENS) if unlimited_dev
            else settings.ASK_TOOL_MAX_TOTAL_TOKENS
        )
    total_tokens = min(ceiling, max(settings.ASK_TOOL_MAX_TOTAL_TOKENS, 32_000 + 4_000 * score))
    rounds = settings.ASK_DURABLE_MAX_ROUNDS
    if rounds is None:
        rounds = max(8, settings.ASK_TOOL_MAX_ROUNDS) if unlimited_dev else settings.ASK_TOOL_MAX_ROUNDS
    output_tokens = settings.ASK_DURABLE_MAX_OUTPUT_TOKENS_PER_ROUND
    if output_tokens is None:
        output_tokens = (
            max(4096, settings.ASK_TOOL_MAX_OUTPUT_TOKENS_PER_ROUND) if unlimited_dev
            else settings.ASK_TOOL_MAX_OUTPUT_TOKENS_PER_ROUND
        )
    return AskExecutionPolicy(
        provider=provider,
        model=model,
        route_mode=mode,
        route_reason=reason,
        complexity_score=score,
        max_rounds=rounds,
        max_total_tokens=total_tokens,
        max_output_tokens_per_round=output_tokens,
        timeout_seconds=(
            max(90.0, settings.ASK_TOOL_TOTAL_TIMEOUT_SECONDS) if unlimited_dev
            else settings.ASK_TOOL_TOTAL_TIMEOUT_SECONDS
        ),
        policy_version=NARRATIVE_EXECUTION_POLICY_VERSION,
    )


def execution_policy_from_payload(raw: object) -> AskExecutionPolicy | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    try:
        provider = raw["provider"]
        model = raw["model"]
        if provider not in {"qwen", "openai"} or not isinstance(model, str) or not model:
            return None
        return AskExecutionPolicy(
            provider=provider,
            model=model,
            route_mode=str(raw["route_mode"]),
            route_reason=str(raw["route_reason"]),
            complexity_score=int(raw["complexity_score"]),
            max_rounds=int(raw["max_rounds"]),
            max_total_tokens=int(raw["max_total_tokens"]),
            max_output_tokens_per_round=int(raw["max_output_tokens_per_round"]),
            timeout_seconds=float(raw["timeout_seconds"]),
            policy_version=str(raw["policy_version"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
