"""Provider-neutral bounded Ask tool loop.

The round codec translates the wire format only. Tool authority, deadlines,
verification, budget accounting, and final-answer validation remain shared.
"""

import asyncio
import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import ceil
from time import monotonic
from typing import Any, Literal, NoReturn, Protocol

import httpx

from app.application.ask.material_scope import current_deferred_material_prompt
from app.application.ask.outfit_description import verified_narration_issue
from app.application.ports.llm import ToolAskAnswer, ToolExecutor, ToolResult, ToolSpec, ToolTrace, ToolUse
from app.application.ports.llm_context import (
    CANDIDATE_IDENTITY_POLICY_VERSIONS,
    COMPACT_ASK_POLICY_VERSIONS,
    COMPANION_POLICY_VERSIONS,
    NARRATIVE_EXECUTION_POLICY_VERSIONS,
    QUALITY_EXECUTION_POLICY_VERSIONS,
    SCHEDULED_DESIGN_POLICY_VERSIONS,
    SELF_CORRECTION_POLICY_VERSIONS,
    UNIFIED_ASK_POLICY_VERSIONS,
    WEATHER_EVIDENCE_POLICY_VERSIONS,
    ProviderRequestLedgerError,
    ToolReplayUnsafe,
    complete_provider_tool_round,
    current_ask_candidate_fingerprint,
    current_ask_execution_policy,
    current_provider_correlation_id,
    load_provider_tool_rounds,
    record_provider_request_failed,
    record_provider_request_started,
    record_provider_response_received,
    record_provider_tool_receipt,
)
from app.config.settings import Settings
from app.infrastructure.llm.request_context import ProviderRequestIdentity, provider_request_identity

_MAX_TOOL_CALLS_PER_ROUND = 4
_MAX_TRACE_TEXT = 12_000
_READ_ONLY_EVIDENCE_TOOLS = frozenset({"search_wardrobe", "get_weather"})


@dataclass
class _ObservedInputBudget:
    """Approximate the next input cost from this Run's actual provider usage.

    JSON byte size is a scaling proxy, NOT a provider tokenizer. The ledger
    still enforces actual reported usage; no estimate is used before one
    provider reports a nonzero prompt count.
    """

    prompt_tokens: int = 0
    prompt_bytes: int = 0

    @staticmethod
    def size(messages: list[dict[str, Any]], definitions: list[dict[str, Any]]) -> int:
        return len(json.dumps(
            {"messages": messages, "tools": definitions}, ensure_ascii=False,
            separators=(",", ":"), default=str, allow_nan=False,
        ).encode("utf-8"))

    def observe(self, tokens: int, size: int) -> None:
        if tokens > 0 and size > 0:
            self.prompt_tokens, self.prompt_bytes = tokens, size

    def estimate(self, size: int) -> int:
        if not self.prompt_bytes:
            return 0
        # Account for growing transcripts and changed advertised tool schemas.
        # A small margin allows protocol overhead to differ between rounds.
        return ceil(self.prompt_tokens * size / self.prompt_bytes) + 64


def _repeated_verification_rejection(trace: Sequence[ToolTrace], tool: str | None) -> bool:
    """Detect two equivalent rejected candidates without new intervening evidence.

    This derives from the trace rebuilt on recovery. Position ordering and an
    unused alternative don't make a primary rejection into a new candidate.
    A new successful read or setup invalidates the comparison.
    """
    if tool is None:
        return False
    seen: set[str] = set()
    evidence: set[str] = set()
    repeated = False
    for entry in trace:
        if entry.tool == tool and entry.result.get("valid") is False:
            positions = entry.arguments.get("positions")
            if not isinstance(positions, list) or not all(type(pos) is int for pos in positions):
                repeated = False
                continue
            relevant = {k: v for k, v in entry.arguments.items() if k not in ("positions", "alternative_positions")}
            key = json.dumps(
                [sorted(positions), relevant, entry.result], ensure_ascii=False, sort_keys=True, default=str,
            )
            repeated = key in seen
            seen.add(key)
        elif entry.status == "success":
            if entry.tool == "update_design_brief":
                seen.clear()
                evidence.clear()
            else:
                key = json.dumps([entry.tool, entry.result], sort_keys=True, ensure_ascii=False, default=str)
                if key not in evidence:
                    seen.clear()
                    evidence.add(key)
            repeated = False
    return repeated


def _has_candidate_probe(content: dict[str, Any]) -> bool:
    probe = content.get("candidate_probe")
    sets = probe.get("position_sets") if isinstance(probe, dict) else None
    return (
        isinstance(sets, list) and 1 <= len(sets) <= 4
        and all(
            isinstance(values, list) and 2 <= len(values) <= 5
            and all(type(value) is int and value > 0 for value in values)
            and len(values) == len(set(values))
            for values in sets
        )
    )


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


_ResumeStage = Literal["setup", "weather", "verification"]


def _outfit_continuation_instruction(stage: _ResumeStage) -> str:
    # Never reuse rejected prose or its proposed item positions as instructions.
    # The original user request and actual tool results remain authoritative.
    if stage == "setup":
        action = (
            "If the original user requested a complete look or a change, call update_design_brief now. "
            "Otherwise answer the actual question as general or item_advice, without activating design."
        )
    elif stage == "weather":
        action = "Read the required actual weather using get_weather before selecting the outfit."
    else:
        action = (
            "Call validate_outfit for a complete candidate that respects the existing task plan. "
            "Use the actual wardrobe evidence and any previous rejection, not any unchecked proposal."
        )
    return (
        "\nThe previous proposed outfit is UNVERIFIED, not a completed result. "
        "Reconsider the original request and continue with the existing permitted tools. "
        + action + " Never claim success without an exact successful verification."
    )


_COMPARISON_FINAL = (
    "\nBoth candidate sets have been independently checked. Finish this turn now. "
    "Choose one exact set: positions or comparison.other_positions from the verified tool result. "
    "Return one JSON object with answer, reply_kind outfit and referenced_items equal to that set. "
    "If neither is suitable, return general with an empty referenced_items array. "
    "Explain the meaningful recorded trade-offs in answer. No more tool calls."
)


def _has_verified_comparison(content: dict[str, Any]) -> bool:
    comparison = content.get("comparison")
    if content.get("valid") is not True or not isinstance(comparison, dict):
        return False
    if comparison.get("stage") != "candidate_comparison":
        return False
    primary, other = content.get("positions"), comparison.get("other_positions")
    if not isinstance(primary, list) or not isinstance(other, list):
        return False
    if not all(
        2 <= len(values) <= 8
        and all(type(value) is int and value > 0 for value in values)
        and len(set(values)) == len(values)
        for values in (primary, other)
    ):
        return False
    return set(primary) != set(other)


def _narration_positions(raw: object, trace: Sequence[ToolTrace]) -> list[int] | None:
    """Only an exact selection in an opted-in successful receipt can be pinned."""
    if (
        not isinstance(raw, list) or not 2 <= len(raw) <= 8
        or any(type(pos) is not int or pos <= 0 for pos in raw)
        or len(raw) != len(set(raw))
    ):
        return None
    for entry in reversed(trace):
        if entry.tool == "update_design_brief" and entry.status == "success":
            break
        result = entry.result
        if (
            entry.tool != "validate_outfit" or result.get("valid") is not True
            or result.get("narration_contract") != "verified_names_v1"
        ):
            continue
        sets = [result.get("positions")]
        alternative = result.get("alternative")
        if isinstance(alternative, dict) and alternative.get("valid") is True:
            sets.append(alternative.get("positions"))
        if _has_verified_comparison(result):
            sets.append(result["comparison"]["other_positions"])
        if any(
            isinstance(values, list) and all(type(pos) is int for pos in values)
            and sorted(values) == sorted(raw) for values in sets
        ):
            return list(raw)
    return None


def _narration_style_evidence(positions: list[int], trace: Sequence[ToolTrace]) -> dict[str, Any] | None:
    """Find style evidence for this exact checked set, never a different alternative."""
    for entry in reversed(trace):
        if entry.tool == "update_design_brief" and entry.status == "success":
            break
        if entry.tool != "validate_outfit" or entry.result.get("valid") is not True:
            continue
        alternative = entry.result.get("alternative")
        candidates = [entry.result]
        if isinstance(alternative, dict) and alternative.get("valid") is True:
            candidates.append(alternative)
        for candidate in candidates:
            values = candidate.get("positions")
            evidence = candidate.get("style_evidence")
            if (
                isinstance(values, list) and all(type(pos) is int for pos in values)
                and sorted(values) == sorted(positions) and isinstance(evidence, dict)
            ):
                return evidence
    return None


def _narration_instruction(positions: list[int], issue: str) -> str:
    return (
        "\nThe outfit has already been checked. Do NOT select again or call tools. "
        f"Keep reply_kind outfit and referenced_items exactly {json.dumps(positions)}. "
        f"Revise ONLY the answer: {issue}. Write a natural, specific stylist explanation for this user's request. "
        "Refer to named selected garments with [[item:N]] only; the marker already includes the name, color "
        "and material. Do not repeat these attributes around it or claim unmeasured physical performance. "
        "Explain the actual style choice, not merely a list. Return one JSON object."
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


class RoundCodec(Protocol):
    def encode(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def decode(self, data: dict[str, Any]) -> dict[str, Any]: ...

    def restore(
        self, *, response_id: str, pending_call_ids: list[str], seen_call_ids: list[str],
        seen_response_ids: list[str], cursor: int, stored: bool,
    ) -> None: ...


def _checkpoint_assistant_message(
    message: dict[str, Any], question: str, offered_tools: set[str],
) -> dict[str, Any]:
    """Persist only normalized tool calls and offered names, never provider prose or outputs."""
    calls = message.get("tool_calls") or []
    normalized: list[dict[str, Any]] = []
    for call in calls[:_MAX_TOOL_CALLS_PER_ROUND]:
        if not isinstance(call, dict):
            raise ProviderRequestLedgerError("provider tool call is not an object")
        call_id = call.get("id")
        function = call.get("function")
        if (not isinstance(call_id, str) or not call_id or len(call_id) > 256
                or not isinstance(function, dict)):
            raise ProviderRequestLedgerError("provider tool call identity is invalid")
        name = function.get("name")
        raw_arguments = function.get("arguments")
        if not isinstance(name, str) or not name or len(name) > 80:
            raise ProviderRequestLedgerError("provider tool name is invalid")
        if not isinstance(raw_arguments, str) or len(raw_arguments) > 12_000:
            raise ProviderRequestLedgerError("provider tool arguments exceed checkpoint limits")
        stored_call: dict[str, Any] = {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": "{}"},
        }
        try:
            arguments = json.loads(raw_arguments, parse_constant=_reject_json_constant)
        except (TypeError, ValueError):
            arguments = None
        if not isinstance(arguments, dict):
            stored_call["replay_error"] = "invalid_arguments"
        elif name == "update_design_brief":
            evidence = arguments.pop("evidence_text", None)
            if evidence is None:
                # The current user message is authoritative when the quote is omitted.
                stored_call["function"]["arguments"] = json.dumps(
                    arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
                )
            elif isinstance(evidence, str) and evidence and (start := question.find(evidence)) >= 0:
                stored_call["evidence_span"] = [start, start + len(evidence)]
                stored_call["function"]["arguments"] = json.dumps(
                    arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
                )
            else:
                stored_call["replay_error"] = "evidence_quote_unrecoverable"
        else:
            stored_call["function"]["arguments"] = json.dumps(
                arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
            )
        normalized.append(stored_call)
    checkpoint = {
        "role": "assistant",
        "content": "",
        "tool_calls": normalized,
        "offered_tools": sorted(offered_tools),
    }
    if len(json.dumps(checkpoint, ensure_ascii=False, separators=(",", ":")).encode()) > 16_384:
        raise ProviderRequestLedgerError("provider tool call checkpoint exceeds storage limits")
    return checkpoint


def _restore_tool_call(call: dict[str, Any], question: str) -> tuple[str, dict[str, Any] | None, str | None]:
    function = call.get("function")
    if not isinstance(function, dict):
        raise ToolReplayUnsafe("checkpointed tool function is invalid")
    name = function.get("name")
    raw_arguments = function.get("arguments")
    if not isinstance(name, str) or not isinstance(raw_arguments, str):
        raise ToolReplayUnsafe("checkpointed tool call is invalid")
    replay_error = call.get("replay_error")
    if replay_error is not None:
        if replay_error not in {"invalid_arguments", "evidence_quote_unrecoverable"}:
            raise ToolReplayUnsafe("checkpointed tool replay error is invalid")
        return name, None, replay_error
    try:
        arguments = json.loads(raw_arguments, parse_constant=_reject_json_constant)
    except (TypeError, ValueError) as exc:
        raise ToolReplayUnsafe("checkpointed tool arguments are invalid") from exc
    if not isinstance(arguments, dict):
        raise ToolReplayUnsafe("checkpointed tool arguments are not an object")
    span = call.get("evidence_span")
    if name == "update_design_brief" and "evidence_text" in arguments:
        raise ToolReplayUnsafe("checkpointed design brief contains an untrusted raw evidence quote")
    if span is not None:
        if name != "update_design_brief" or (
            not isinstance(span, list) or len(span) != 2 or type(span[0]) is not int
            or type(span[1]) is not int or span[0] < 0 or span[1] <= span[0]
            or span[1] > len(question) or "evidence_text" in arguments
        ):
            raise ToolReplayUnsafe("checkpointed evidence span is invalid")
        arguments["evidence_text"] = question[span[0]:span[1]]
    return name, arguments, None


def _tool_receipt(name: str, result: ToolResult, replay_policy: str) -> dict[str, Any]:
    # Include the private turn-local position map in the digest for new
    # Designer executions. Identical-looking garments must not alias.
    value = (
        {"content": result.content, "position_sha256": result.replay_context_sha256}
        if result.replay_context_sha256 is not None else result.content
    )
    payload = json.dumps(
        value, ensure_ascii=False, default=str, allow_nan=False, sort_keys=True, separators=(",", ":"),
    )
    return {
        "tool": name[:80],
        "status": "completed",
        "replay_policy": replay_policy,
        "result_sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }


async def run_ask_tool_loop(
    system_prompt: str,
    question: str,
    tools: Sequence[ToolSpec],
    execute: ToolExecutor,
    *,
    settings: Settings,
    provider: Literal["qwen", "openai"],
    model: str,
    url: str,
    api_key: str,
    logger: Any,
    provider_request_id: Callable[..., str | None],
    extra_payload: dict[str, Any],
    codec: RoundCodec | None = None,
    json_mode: bool = False,
    max_rounds: int = 5,
) -> ToolAskAnswer:
    """Run a bounded model/tool loop using the existing Ask safety policy."""
    if not api_key:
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

    def domain_selection() -> ToolAskAnswer | None:
        # These tools only propose a domain action. Return after journaling
        # its receipts; the owning transaction alone can execute and save it.
        if successful_calls.get("plan_packing") or successful_calls.get("lookup_exact"):
            return ToolAskAnswer(text="", tokens_used=tokens, used=used, rounds=rounds, tool_trace=trace)
        return None

    verification_tool = next((tool.name for tool in tools if tool.stage == "verification"), None)
    outfit_check = next((tool.name for tool in tools if tool.name == "validate_outfit"), None)
    evidence_tools = {tool.name for tool in tools if tool.stage is None} & _READ_ONLY_EVIDENCE_TOOLS
    execution_policy = current_ask_execution_policy()
    if execution_policy is not None and (
        execution_policy.provider != provider or execution_policy.model != model
    ):
        raise ToolReplayUnsafe("active provider does not match the pinned Durable Ask policy")
    tool_timeout = (
        execution_policy.timeout_seconds if execution_policy is not None
        else settings.ASK_TOOL_TOTAL_TIMEOUT_SECONDS
    )
    max_total_tokens = (
        execution_policy.max_total_tokens if execution_policy is not None
        else settings.ASK_TOOL_MAX_TOTAL_TOKENS
    )
    max_output_tokens = (
        execution_policy.max_output_tokens_per_round if execution_policy is not None
        else settings.ASK_TOOL_MAX_OUTPUT_TOKENS_PER_ROUND
    )
    quality_execution = (
        execution_policy is not None and execution_policy.policy_version in QUALITY_EXECUTION_POLICY_VERSIONS
    )
    narrative_execution = (
        execution_policy is not None and execution_policy.policy_version in NARRATIVE_EXECUTION_POLICY_VERSIONS
    )
    self_correction = (
        execution_policy is not None and execution_policy.policy_version in SELF_CORRECTION_POLICY_VERSIONS
    )
    scheduled_design = (
        execution_policy is not None and execution_policy.policy_version in SCHEDULED_DESIGN_POLICY_VERSIONS
        and setup_tool is not None and verification_tool is not None
    )
    initial_fingerprint = current_ask_candidate_fingerprint()
    strict_candidate_replay = (
        execution_policy is not None and (
            (scheduled_design and execution_policy.policy_version in CANDIDATE_IDENTITY_POLICY_VERSIONS)
            or (execution_policy.policy_version in COMPACT_ASK_POLICY_VERSIONS and initial_fingerprint is not None)
        )
    )
    if strict_candidate_replay and (
        not isinstance(initial_fingerprint, str) or len(initial_fingerprint) != 64
    ):
        raise ToolReplayUnsafe("Designer candidate identity is missing")
    contextual_design = (
        scheduled_design and execution_policy is not None
        and execution_policy.policy_version in WEATHER_EVIDENCE_POLICY_VERSIONS
    )
    weather_required = False
    weather_attempted = False
    weather_satisfied = False
    measured_budget = scheduled_design or (
        execution_policy is not None and execution_policy.policy_version in COMPANION_POLICY_VERSIONS
    )
    input_budget = _ObservedInputBudget()
    candidate_probe_ready = False
    candidate_probe_sampled = False
    sampled_exploration_offered = False
    probe_check_offered = False
    scheduled_checks = 0
    setup_failed_rounds = 0
    deferred_reference = current_deferred_material_prompt()
    if deferred_reference and setup_tool is None:
        raise ToolReplayUnsafe("material reference requires a Designer setup tool")
    reference_injected = False
    optional_setup = (
        execution_policy is not None and execution_policy.policy_version in UNIFIED_ASK_POLICY_VERSIONS
        and not deferred_reference and any(tool.stage == "setup" and tool.setup_optional for tool in tools)
    )
    setup_done = setup_tool is None
    setup_attempted = False

    def setup_required() -> bool:
        return not setup_done and (not optional_setup or setup_attempted)

    def effective_prompt() -> str:
        return system_prompt + (deferred_reference if setup_done else "")

    def tool_message_content(value: Any) -> str:
        return json.dumps(
            value, ensure_ascii=False, default=str, allow_nan=False,
            separators=(",", ":") if scheduled_design else None,
        )

    verified = False
    comparison_ready = False
    auth_headers = {"Authorization": f"Bearer {api_key}"}
    used: list[ToolUse] = []
    trace: list[ToolTrace] = []
    tokens = 0
    rounds = 0
    round_limit = min(max_rounds, execution_policy.max_rounds) if execution_policy is not None else max_rounds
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
    repeated_rejection_stop = False
    reserved_final_round = False
    narration_selection: list[int] | None = None
    narration_original: str | None = None
    narration_repair_attempted = False
    narration_repair_succeeded = False
    continuation_used = False
    pending_continuation: _ResumeStage | None = None

    def unfinished_stage() -> _ResumeStage | None:
        if not (self_correction and scheduled_design and optional_setup) or verified:
            return None
        if not setup_done:
            return "setup"
        if weather_required and not weather_satisfied:
            return None if weather_attempted else "weather"
        return "verification"

    def continuation_tool(stage: _ResumeStage) -> str | None:
        return {"setup": setup_tool, "weather": "get_weather", "verification": verification_tool}[stage]

    def continuation_rounds(stage: _ResumeStage) -> int:
        # Setup/verification/final, weather/verification/final, or verification/final.
        return 2 if stage == "verification" else 3

    response: httpx.Response | None = None
    identity: ProviderRequestIdentity | None = None
    try:
        async with (
            asyncio.timeout(tool_timeout) as deadline,
            httpx.AsyncClient(timeout=settings.LLM_ASK_TIMEOUT_SECONDS) as client,
        ):
            checkpoint_rounds = await load_provider_tool_rounds()
            if checkpoint_rounds:
                if codec is not None and not callable(getattr(codec, "restore", None)):
                    raise ToolReplayUnsafe("provider codec cannot restore a tool round")
                tool_specs = {tool.name: tool for tool in tools}
                seen_call_ids: set[str] = set()
                seen_response_ids: list[str] = []
                last_row: dict[str, Any] | None = None
                last_tool_call_ids: list[str] = []
                last_tool_message_count = 0
                final_checkpoint = False
                for row_index, checkpoint in enumerate(checkpoint_rounds):
                    if checkpoint.get("round_number") != row_index + 1:
                        raise ToolReplayUnsafe("provider tool round sequence is incomplete")
                    if checkpoint.get("provider") != provider or checkpoint.get("model") != model:
                        raise ToolReplayUnsafe("checkpointed provider/model differs from the pinned Run")
                    tokens += max(0, int(checkpoint.get("tokens_used") or 0))
                    prompt_tokens_total += max(0, int(checkpoint.get("prompt_tokens") or 0))
                    completion_tokens_total += max(0, int(checkpoint.get("completion_tokens") or 0))
                    response_id = checkpoint.get("response_id")
                    if isinstance(response_id, str) and response_id:
                        seen_response_ids.append(response_id)
                    status = checkpoint.get("round_status")
                    stored_message = checkpoint.get("assistant_message")
                    if isinstance(stored_message, str):
                        try:
                            stored_message = json.loads(stored_message)
                        except json.JSONDecodeError as exc:
                            raise ToolReplayUnsafe("checkpointed assistant message is invalid") from exc
                    if (
                        not isinstance(stored_message, dict)
                        or stored_message.get("role") != "assistant"
                        or stored_message.get("content") != ""
                    ):
                        raise ToolReplayUnsafe("checkpointed assistant message is missing or contains prose")
                    if (
                        strict_candidate_replay
                        and stored_message.get("candidate_snapshot_sha256") != initial_fingerprint
                    ):
                        raise ToolReplayUnsafe("Designer candidate positions changed since the original provider round")
                    stored_calls = stored_message.get("tool_calls") or []
                    # A provider final with a categorical continuation marker
                    # is not a terminal result. Recover it before ordinary
                    # final-checkpoint handling, using only the replayed facts.
                    if "execution_continuation" in stored_message:
                        stage = unfinished_stage()
                        offered_at_skip = stored_message.get("offered_tools")
                        if (
                            stage is None or stored_message["execution_continuation"] != stage
                            or continuation_used or final_checkpoint or status != "final" or stored_calls
                            or stored_message.get("narration_positions") is not None
                            or not isinstance(offered_at_skip, list)
                            or any(not isinstance(name, str) for name in offered_at_skip)
                            or not set(offered_at_skip).issubset(tool_specs)
                            or continuation_tool(stage) not in offered_at_skip
                            or row_index + 1 + continuation_rounds(stage) > round_limit
                            or tokens >= max_total_tokens
                        ):
                            raise ToolReplayUnsafe("invalid unfinished-outfit continuation checkpoint")
                        if measured_budget:
                            input_budget.observe(
                                max(0, int(checkpoint.get("prompt_tokens") or 0)),
                                input_budget.size(messages, [
                                    tool for tool in tool_defs if tool["function"]["name"] in offered_at_skip
                                ]),
                            )
                        continuation_used = True
                        pending_continuation = stage
                        messages[0] = {
                            "role": "system", "content": effective_prompt() + _outfit_continuation_instruction(stage),
                        }
                        rounds = row_index + 1
                        last_row = checkpoint
                        last_tool_call_ids = []
                        last_tool_message_count = 0
                        continue
                    if pending_continuation is not None:
                        # A following response already consumed the corrective
                        # request. Do not issue a second repair after recovery.
                        pending_continuation = None
                        messages[0] = {"role": "system", "content": effective_prompt()}
                    if status == "budget_exhausted":
                        if row_index != len(checkpoint_rounds) - 1 or stored_calls:
                            raise ToolReplayUnsafe("budget checkpoint is not terminal")
                        return ToolAskAnswer(
                            text="", tokens_used=tokens, used=used, rounds=row_index + 1,
                            tool_trace=trace,
                            failure_reason="weather_context_unavailable" if weather_required and not weather_satisfied
                            else "budget_exhausted",
                        )
                    if status == "final":
                        if narrative_execution and "narration_positions" in stored_message:
                            selection = _narration_positions(stored_message["narration_positions"], trace)
                            if selection is None or (
                                narration_selection is not None and narration_selection != selection
                            ):
                                raise ToolReplayUnsafe("checkpointed narration selection is not the checked outfit")
                            narration_selection = selection
                            # No provider prose or preference payload is stored
                            # in the private checkpoint. On recovery retain the
                            # checked IDs and let the domain render a safe fallback.
                            narration_original = json.dumps({
                                "answer": "", "reply_kind": "outfit", "referenced_items": selection,
                            })
                        if weather_required and not weather_satisfied:
                            if row_index != len(checkpoint_rounds) - 1 or stored_calls:
                                raise ToolReplayUnsafe("required weather failure must terminate the design")
                            return ToolAskAnswer(
                                text="", tokens_used=tokens, used=used, rounds=row_index + 1,
                                tool_trace=trace, failure_reason="weather_context_unavailable",
                            )
                        if scheduled_design and setup_required():
                            if row_index != len(checkpoint_rounds) - 1 or stored_calls:
                                raise ToolReplayUnsafe("setup rejection must terminate scheduled design")
                            return ToolAskAnswer(
                                text="", tokens_used=tokens, used=used, rounds=row_index + 1,
                                tool_trace=trace, failure_reason="design_setup_rejected",
                            )
                        if measured_budget:
                            messages[0] = {"role": "system", "content": effective_prompt()}
                            input_budget.observe(
                                max(0, int(checkpoint.get("prompt_tokens") or 0)),
                                input_budget.size(messages, []),
                            )
                        if stored_calls:
                            raise ToolReplayUnsafe("final checkpoint unexpectedly contains tool calls")
                        final_checkpoint = True
                        last_row = checkpoint
                        rounds = row_index + 1
                        continue
                    if final_checkpoint:
                        raise ToolReplayUnsafe("tool calls followed a final response checkpoint")
                    if status not in {"tool_calls_pending", "tools_completed"}:
                        raise ToolReplayUnsafe("provider tool round has no safe recovery state")
                    if (
                        not isinstance(stored_calls, list) or not stored_calls
                        or len(stored_calls) > _MAX_TOOL_CALLS_PER_ROUND
                    ):
                        raise ToolReplayUnsafe("checkpointed tool call list is invalid")
                    offered_tools = stored_message.get("offered_tools")
                    if (not isinstance(offered_tools, list)
                            or any(not isinstance(name, str) for name in offered_tools)):
                        raise ToolReplayUnsafe("checkpointed offered-tool set is invalid")
                    offered_names = set(offered_tools)
                    if measured_budget:
                        messages[0] = {"role": "system", "content": effective_prompt()}
                        input_budget.observe(
                            max(0, int(checkpoint.get("prompt_tokens") or 0)),
                            input_budget.size(messages, [
                                tool for tool in tool_defs if tool["function"]["name"] in offered_names
                            ]),
                        )
                        if candidate_probe_ready and offered_names == {verification_tool}:
                            probe_check_offered = True
                        if candidate_probe_sampled and "search_wardrobe" in offered_names:
                            sampled_exploration_offered = True
                    receipts = checkpoint.get("tool_receipts")
                    if isinstance(receipts, str):
                        try:
                            receipts = json.loads(receipts)
                        except json.JSONDecodeError as exc:
                            raise ToolReplayUnsafe("checkpointed tool receipts are invalid") from exc
                    if not isinstance(receipts, dict):
                        raise ToolReplayUnsafe("checkpointed tool receipts are missing")
                    call_ids = [
                        call.get("id") if isinstance(call, dict) else None for call in stored_calls
                    ]
                    if any(not isinstance(call_id, str) or not call_id for call_id in call_ids):
                        raise ToolReplayUnsafe("checkpointed tool call ID is invalid")
                    call_id_set = set(call_ids)
                    if set(receipts).difference(call_id_set):
                        raise ToolReplayUnsafe("checkpointed tool receipts contain unknown calls")
                    if status == "tools_completed" and any(
                        not isinstance(receipts.get(call_id), dict) for call_id in call_id_set
                    ):
                        raise ToolReplayUnsafe("completed tool round is missing a receipt")
                    provider_calls: list[dict[str, Any]] = []
                    replay_calls: list[tuple[str, str, dict[str, Any] | None, str | None, ToolSpec | None]] = []
                    for call in stored_calls:
                        if not isinstance(call, dict):
                            raise ToolReplayUnsafe("checkpointed tool call is invalid")
                        name, arguments, replay_error = _restore_tool_call(call, question)
                        call_id = call.get("id")
                        spec = tool_specs.get(name)
                        if (not isinstance(call_id, str) or not call_id or call_id in seen_call_ids
                                or (spec is None and name in offered_names)):
                            raise ToolReplayUnsafe("checkpointed tool identity is invalid")
                        receipt = receipts.get(call_id)
                        expected_replay_policy = spec.replay_policy if spec is not None else "fail_closed"
                        if receipt is not None and (
                            not isinstance(receipt, dict)
                            or receipt.get("tool") != name
                            or receipt.get("status") != "completed"
                            or receipt.get("replay_policy") != expected_replay_policy
                            or not isinstance(receipt.get("result_sha256"), str)
                            or len(receipt["result_sha256"]) != 64
                            or any(char not in "0123456789abcdef" for char in receipt["result_sha256"])
                        ):
                            raise ToolReplayUnsafe("checkpointed tool receipt does not match its tool")
                        seen_call_ids.add(call_id)
                        provider_arguments = arguments if arguments is not None else {}
                        provider_calls.append({
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(
                                    provider_arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
                                ),
                            },
                        })
                        replay_calls.append((call_id, name, arguments, replay_error, spec))
                    messages.append({"role": "assistant", "content": "", "tool_calls": provider_calls})
                    last_tool_call_ids = [entry[0] for entry in replay_calls]
                    last_tool_message_count = len(replay_calls)
                    for call_id, name, arguments, replay_error, spec in replay_calls:
                        started = monotonic()
                        if optional_setup and name == setup_tool and name in offered_names:
                            setup_attempted = True
                        limit = max_successful_calls.get(name)
                        limit_reached = (limit is not None and successful_calls.get(name, 0) >= limit) or (
                            weather_required and name == "get_weather" and weather_attempted
                        )
                        if limit_reached:
                            result = ToolResult({
                                "error": "tool_call_limit_reached",
                                "message": "This evidence has already been retrieved for the current Ask. "
                                           "Use the existing result; do not request it again.",
                            }, "")
                        elif name not in offered_names:
                            result = ToolResult({"error": "tool_not_available"}, "")
                        elif spec is None:
                            result = ToolResult({"error": "tool_not_available"}, "")
                        elif replay_error is not None:
                            result = ToolResult({"error": replay_error}, "")
                        elif spec.replay_policy != "reexecute":
                            raise ToolReplayUnsafe("checkpointed tool is not safe to replay")
                        else:
                            phase = "tool"
                            if weather_required and name == "get_weather":
                                weather_attempted = True
                            result = await execute(name, arguments or {})
                        previous_receipt = receipts.get(call_id)
                        if strict_candidate_replay and previous_receipt is not None:
                            expected_receipt = _tool_receipt(
                                name, result, spec.replay_policy if spec is not None else "fail_closed",
                            )
                            if previous_receipt != expected_receipt:
                                raise ToolReplayUnsafe("Designer tool evidence changed during recovery")
                        content = _trace_payload(result.content)
                        failed = bool(content.get("error")) or (
                            isinstance(result.content, dict) and result.content.get("valid") is False
                        )
                        trace.append(ToolTrace(
                            tool=name, arguments=_trace_payload(arguments or {}), result=content,
                            status="error" if failed else "success",
                            duration_ms=max(0, round((monotonic() - started) * 1000)),
                        ))
                        if not failed:
                            successful_calls[name] = successful_calls.get(name, 0) + 1
                        if not failed and isinstance(result.content, dict):
                            if name == setup_tool and result.content.get("updated") is True:
                                setup_done = True
                                weather_required = contextual_design and result.content.get("weather_required") is True
                                weather_attempted = False
                                weather_satisfied = False
                                verified = False
                                comparison_ready = False
                                evidence_seen.clear()
                                candidate_probe_ready = scheduled_design and _has_candidate_probe(result.content)
                                probe = result.content.get("candidate_probe")
                                candidate_probe_sampled = (
                                    strict_candidate_replay and candidate_probe_ready and isinstance(probe, dict)
                                    and probe.get("sampled") is True
                                )
                                if candidate_probe_sampled:
                                    max_successful_calls.setdefault("search_wardrobe", 1)
                                sampled_exploration_offered = False
                                probe_check_offered = False
                            elif weather_required and name == "get_weather":
                                weather_satisfied = True
                            elif name == outfit_check and _has_verified_comparison(result.content):
                                comparison_ready = True
                                verified = True
                            elif name == verification_tool and result.content.get("valid") is True:
                                verified = True
                        if name in evidence_tools:
                            read_calls += 1
                            cache_hits += int(result.cache_hit)
                        if name in evidence_tools and not failed:
                            evidence = json.dumps(
                                result.content, ensure_ascii=False, default=str, allow_nan=False,
                                sort_keys=True, separators=(",", ":"),
                            )
                            evidence_seen.add((name, hashlib.sha256(evidence.encode()).digest()))
                        if result.summary and not failed:
                            use = ToolUse(tool=name, summary=result.summary)
                            if not result.cache_hit or use not in used:
                                used.append(use)
                        await record_provider_tool_receipt(
                            checkpoint["request_attempt_id"],
                            call_id=call_id,
                            receipt=_tool_receipt(
                                name, result, spec.replay_policy if spec is not None else "fail_closed",
                            ),
                        )
                        messages.append({
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": tool_message_content(result.content),
                        })
                        phase = "provider"
                    await complete_provider_tool_round(checkpoint["request_attempt_id"])
                    rounds = row_index + 1
                    last_row = checkpoint
                    if selected_action := domain_selection():
                        if row_index != len(checkpoint_rounds) - 1:
                            raise ToolReplayUnsafe("unexpected provider rounds after domain selection")
                        return selected_action
                    if weather_required and offered_names == {"get_weather"} and not weather_satisfied:
                        if row_index != len(checkpoint_rounds) - 1:
                            raise ToolReplayUnsafe("required weather failure must terminate the design")
                        return ToolAskAnswer(
                            text="", tokens_used=tokens, used=used, rounds=rounds,
                            tool_trace=trace, failure_reason="weather_context_unavailable",
                        )
                    if scheduled_design and setup_required():
                        setup_failed_rounds += 1
                        if setup_failed_rounds >= 2:
                            if row_index != len(checkpoint_rounds) - 1:
                                raise ToolReplayUnsafe("setup rejection must terminate scheduled design")
                            return ToolAskAnswer(
                                text="", tokens_used=tokens, used=used, rounds=rounds,
                                tool_trace=trace, failure_reason="design_setup_rejected",
                            )
                if last_row is None:
                    raise ToolReplayUnsafe("provider tool recovery has no final checkpoint")
                if final_checkpoint:
                    final_repair_attempted = True
                    round_limit = max(round_limit, rounds + 1)
                    recovery_instruction = (
                        _FINAL_JSON_REPAIR if json_mode
                        else "\nFinish the answer using the existing evidence. Do not call tools."
                    )
                    if narration_selection is not None:
                        recovery_instruction = _narration_instruction(narration_selection, "restore verified narration")
                        narration_repair_attempted = True
                    messages[0] = {"role": "system", "content": effective_prompt() + recovery_instruction}
                    reference_injected = setup_done
                    last_tool_call_ids = []
                    last_tool_message_count = 0
                if codec is not None:
                    if (
                        len(seen_response_ids) != len(checkpoint_rounds)
                        or not seen_response_ids
                        or not isinstance(last_row.get("response_id"), str)
                    ):
                        raise ToolReplayUnsafe("Responses API recovery is missing its response chain")
                    if not last_row.get("stored"):
                        raise ToolReplayUnsafe("Responses API recovery requires a stored response chain")
                    try:
                        codec.restore(
                            response_id=last_row["response_id"],
                            pending_call_ids=last_tool_call_ids,
                            seen_call_ids=sorted(seen_call_ids),
                            seen_response_ids=seen_response_ids,
                            cursor=len(messages) - last_tool_message_count,
                            stored=True,
                        )
                    except ValueError as exc:
                        raise ToolReplayUnsafe("Responses API response chain cannot be restored") from exc
            while True:
                # Setup may be reconstructed from a checkpoint or completed in
                # this activity. Only then can the next provider round read
                # reference facts. Setup never sees the material suffix.
                if deferred_reference and setup_done and not reference_injected:
                    messages[0] = {"role": "system", "content": effective_prompt()}
                    reference_injected = True
                if pending_continuation is not None:
                    messages[0] = {
                        "role": "system",
                        "content": effective_prompt() + _outfit_continuation_instruction(pending_continuation),
                    }
                rounds += 1
                available_defs = [
                    tool for tool in tool_defs
                    if (tool["function"]["name"] not in max_successful_calls
                        or successful_calls.get(tool["function"]["name"], 0)
                        < max_successful_calls[tool["function"]["name"]])
                ]
                if setup_done and setup_tool is not None:
                    available_defs = [
                        tool for tool in available_defs
                        if tool["function"]["name"] not in {"plan_packing", "lookup_exact"}
                    ]
                if optional_setup and not setup_done:
                    # Chat and factual reads do not activate or validate a design.
                    available_defs = [
                        tool for tool in available_defs
                        if tool["function"]["name"] != verification_tool
                        and (tool["function"]["name"] != setup_tool or setup_attempted or rounds + 2 <= round_limit)
                    ]
                final = rounds >= round_limit or not available_defs or verified or final_repair_attempted
                if quality_execution and not final and not setup_required():
                    # Only stop equivalent failed validations. Changed candidates
                    # and new evidence still have the full pinned budget.
                    if _repeated_verification_rejection(trace, verification_tool or outfit_check):
                        repeated_rejection_stop = True
                        no_progress_stop = True
                        final = True
                        messages[0] = {"role": "system", "content": effective_prompt() + (
                            "\nThe same candidate was rejected again without new evidence. "
                            "Finish using the actual tool results. Explain the specific obstacle, "
                            "offer a useful next step or ask one needed question. "
                            "Never claim that the rejected outfit was verified or saved."
                        )}
                    elif not weather_required or weather_satisfied:
                        next_input = input_budget.estimate(input_budget.size(messages, available_defs))
                        final_input = input_budget.estimate(input_budget.size(messages, []))
                        # Keep room for a real final answer, including the next
                        # tool receipt. Do not impose a small output ceiling on
                        # otherwise affordable tool rounds.
                        final_reserve = final_input + min(max_output_tokens, 2048) + 512
                        if next_input and max_total_tokens - tokens < next_input + 512 + final_reserve:
                            reserved_final_round = True
                            final = True
                if weather_required:
                    # Required weather gets one focused read after setup. No
                    # duplicate weather lookups, even after a successful read.
                    if weather_satisfied:
                        available_defs = [tool for tool in available_defs if tool["function"]["name"] != "get_weather"]
                    elif final or not any(tool["function"]["name"] == "get_weather" for tool in available_defs):
                        return ToolAskAnswer(
                            text="", tokens_used=tokens, used=used, rounds=rounds - 1,
                            tool_trace=trace, failure_reason="weather_context_unavailable",
                        )
                if comparison_ready and final and json_mode and not final_repair_attempted:
                    messages[0] = {"role": "system", "content": effective_prompt() + _COMPARISON_FINAL}
                if verified and not final_repair_attempted:
                    final_answer_deadline = asyncio.get_running_loop().time() + settings.LLM_ASK_TIMEOUT_SECONDS
                    original_deadline = deadline.when()
                    deadline.reschedule(
                        min(original_deadline, final_answer_deadline)
                        if original_deadline is not None else final_answer_deadline
                    )
                required_tool = None
                remaining_tokens = max_total_tokens - tokens
                # A real feasible snapshot, not a model's self-assessment,
                # makes the first post-setup verification mandatory. If it
                # fails, the ordinary read path remains available while there
                # is enough budget for a check and a final answer.
                if not final:
                    if setup_required():
                        required_tool = setup_tool
                    elif weather_required and not weather_satisfied:
                        required_tool = "get_weather"
                    elif pending_continuation == "verification":
                        required_tool = verification_tool
                    elif scheduled_design and candidate_probe_ready and not probe_check_offered:
                        # A sampled closet is not exhaustive. Permit one
                        # focused evidence round ONLY if both check and final
                        # still fit the measured remaining budget and round cap.
                        estimated = input_budget.estimate(input_budget.size(messages, available_defs))
                        can_explore_sample = (
                            candidate_probe_sampled and not sampled_exploration_offered and estimated > 0
                            and rounds + 2 <= round_limit
                            and remaining_tokens >= 3 * (estimated + 256)
                        )
                        if not can_explore_sample:
                            required_tool = verification_tool
                            scheduled_checks += 1
                    elif rounds == round_limit - 1 and (setup_done or not optional_setup):
                        required_tool = verification_tool or (outfit_check if last_check_only else None)
                    elif scheduled_design and (candidate_probe_ready or (weather_required and weather_satisfied)):
                        estimated = input_budget.estimate(input_budget.size(messages, available_defs))
                        if (candidate_probe_sampled and sampled_exploration_offered) or (
                            estimated and remaining_tokens < 3 * (estimated + 256)
                        ):
                            required_tool = verification_tool
                            scheduled_checks += 1
                offered = (
                    [tool for tool in available_defs if tool["function"]["name"] == required_tool]
                    if required_tool is not None else available_defs
                )
                if scheduled_design and final:
                    # Do not pay to resend unused tool schemas in the final
                    # natural-language round. Historical call/receipt messages
                    # still contain the complete verified evidence.
                    offered = []
                offered_names = {tool["function"]["name"] for tool in offered}
                if scheduled_design and candidate_probe_ready and required_tool == verification_tool:
                    probe_check_offered = True
                if candidate_probe_sampled and not final and "search_wardrobe" in offered_names:
                    sampled_exploration_offered = True
                logical_input_size = input_budget.size(messages, offered) if measured_budget else 0
                estimated_input = input_budget.estimate(logical_input_size) if measured_budget else 0
                output_allowance = min(max_output_tokens, remaining_tokens - estimated_input)
                if quality_execution and not final and not setup_required() and estimated_input:
                    # Allocate final narration headroom before allowing another
                    # provider/tool round. This remains an estimate, never a
                    # substitute for actual provider usage accounting.
                    reserve = (
                        input_budget.estimate(input_budget.size(messages, [])) + min(max_output_tokens, 2048) + 512
                    )
                    output_allowance = min(output_allowance, max(128, remaining_tokens - estimated_input - reserve))
                elif scheduled_design and not quality_execution and not final and required_tool is not None:
                    output_allowance = min(output_allowance, 512 if required_tool == verification_tool else 1024)
                if remaining_tokens <= 0 or (measured_budget and output_allowance < 128):
                    if narration_original is not None:
                        return ToolAskAnswer(
                            text=narration_original, tokens_used=tokens, used=used,
                            rounds=rounds - 1, tool_trace=trace,
                        )
                    # Do not issue an obviously unaffordable paid request.
                    # A forecast is approximate; report budget exhaustion, not
                    # a fabricated answer or an unverified outfit.
                    return ToolAskAnswer(
                        text="", tokens_used=tokens, used=used, rounds=rounds - int(measured_budget),
                        tool_trace=trace,
                        failure_reason="weather_context_unavailable" if weather_required and not weather_satisfied
                        else "budget_exhausted",
                    )
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "temperature": 0.0 if final_repair_attempted else (0.2 if verified else 0.8),
                    "max_tokens": output_allowance,
                    **extra_payload,
                }
                if tool_defs and not (scheduled_design and final):
                    payload["tools"] = offered
                    if final:
                        payload["tool_choice"] = "none"
                    elif required_tool is not None and (
                        required_tool == verification_tool
                        or (weather_required and required_tool == "get_weather") or (
                            required_tool == setup_tool and (deferred_reference or scheduled_design)
                        )
                    ):
                        payload["tool_choice"] = {"type": "function", "function": {"name": required_tool}}
                    else:
                        payload["tool_choice"] = "auto"
                if json_mode:
                    payload["response_format"] = {"type": "json_object"}
                identity = None
                wire_payload = codec.encode(payload) if codec is not None else payload
                identity = provider_request_identity(provider, url)
                request_started = monotonic()
                await record_provider_request_started(
                    identity.request_attempt_id, provider=provider, model=model,
                    operation="tool_round", client_request_id=identity.client_request_id,
                )
                response = await client.post(
                    url, headers={**auth_headers, **identity.headers},
                    json=wire_payload,
                )
                response.raise_for_status()
                raw_data = response.json()
                usage_total, usage_prompt, usage_completion = _extract_usage(raw_data)
                if measured_budget:
                    input_budget.observe(usage_prompt, logical_input_size)
                response_id = raw_data.get("id")
                response_model = raw_data.get("model")
                tokens += usage_total
                over_budget = tokens > max_total_tokens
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
                    provider_request_id=provider_request_id(response, raw_data),
                    duration_ms=round((monotonic() - request_started) * 1000),
                    tools_offered=[tool["function"]["name"] for tool in offered],
                    final=final,
                )
                data = codec.decode(raw_data) if codec is not None else raw_data
                message = data["choices"][0]["message"]
                calls = message.get("tool_calls") or []
                # Consume the one corrective dispatch, including a response
                # that again declines tools. No duplicate continuation is
                # possible even if the provider ignores the correction.
                if pending_continuation is not None:
                    pending_continuation = None
                    messages[0] = {"role": "system", "content": effective_prompt()}
                resume_stage = unfinished_stage()
                resume_now = False
                if (
                    resume_stage is not None and not continuation_used and not final and not calls and json_mode
                    and not over_budget and continuation_tool(resume_stage) in offered_names
                    and rounds + continuation_rounds(resume_stage) <= round_limit
                    and (codec is None or raw_data.get("store") is True)
                ):
                    proposal = _valid_ask_envelope(str(message.get("content") or ""))
                    if proposal is not None and json.loads(proposal).get("reply_kind") == "outfit":
                        revised = [
                            {"role": "system",
                             "content": effective_prompt() + _outfit_continuation_instruction(resume_stage)},
                            *messages[1:],
                        ]
                        # Use measured input cost only as a conservative
                        # admission estimate; actual usage and deadline still bind.
                        estimate = input_budget.estimate(input_budget.size(revised, available_defs))
                        resume_now = max_total_tokens - tokens >= continuation_rounds(resume_stage) * (
                            estimate + min(max_output_tokens, 512)
                        )
                if narrative_execution and json_mode and not calls and narration_selection is None and verified:
                    candidate_envelope = _valid_ask_envelope(str(message.get("content") or ""))
                    if candidate_envelope is not None:
                        candidate = json.loads(candidate_envelope)
                        if candidate.get("reply_kind") == "outfit":
                            selection = _narration_positions(candidate.get("referenced_items"), trace)
                            if selection is not None:
                                narration_selection = selection
                                narration_original = candidate_envelope
                if resume_now and resume_stage is not None:
                    checkpoint_message = {
                        "role": "assistant", "content": "", "execution_continuation": resume_stage,
                        "offered_tools": sorted(offered_names),
                    }
                    checkpoint_status = "final"
                elif narration_selection is not None:
                    # A prose-only round cannot introduce tool effects. Preserve
                    # the exact verified selection even on an over-budget reply.
                    checkpoint_message = {
                        "role": "assistant", "content": "", "narration_positions": narration_selection,
                    }
                    checkpoint_status = "final"
                elif over_budget:
                    checkpoint_message = {"role": "assistant", "content": ""}
                    checkpoint_status = "budget_exhausted"
                elif final or not calls:
                    checkpoint_message = {"role": "assistant", "content": ""}
                    checkpoint_status = "final"
                else:
                    checkpoint_message = _checkpoint_assistant_message(message, question, offered_names)
                    checkpoint_status = "tool_calls_pending"
                if strict_candidate_replay:
                    assert initial_fingerprint is not None
                    checkpoint_message["candidate_snapshot_sha256"] = initial_fingerprint
                await record_provider_response_received(
                    identity.request_attempt_id,
                    provider_request_id=provider_request_id(response, raw_data),
                    response_id=response_id if provider == "openai" and isinstance(response_id, str) else None,
                    response_model=response_model if provider == "openai" and isinstance(response_model, str) else None,
                    stored=provider == "openai" and raw_data.get("store") is True,
                    http_status=response.status_code, tokens_used=usage_total,
                    round_number=rounds, assistant_message=checkpoint_message,
                    round_status=checkpoint_status, prompt_tokens=usage_prompt,
                    completion_tokens=usage_completion,
                )
                if resume_now and resume_stage is not None:
                    continuation_used = True
                    pending_continuation = resume_stage
                    continue
                if over_budget and calls and narration_original is None:
                    logger.warning(
                        "ask.tool_loop.budget_exhausted",
                        budget_tokens=max_total_tokens,
                        actual_tokens=tokens,
                        rounds=rounds,
                    )
                    return ToolAskAnswer(
                        text="", tokens_used=tokens, used=used, rounds=rounds,
                        tool_trace=trace,
                        failure_reason="weather_context_unavailable" if weather_required and not weather_satisfied
                        else "budget_exhausted",
                    )
                if final or not calls:
                    if weather_required and not weather_satisfied:
                        return ToolAskAnswer(
                            text="", tokens_used=tokens, used=used, rounds=rounds,
                            tool_trace=trace, failure_reason="weather_context_unavailable",
                        )
                    if scheduled_design and setup_required():
                        return ToolAskAnswer(
                            text="", tokens_used=tokens, used=used, rounds=rounds,
                            tool_trace=trace, failure_reason="design_setup_rejected",
                        )
                    raw = str(message.get("content") or "")
                    if not json_mode:
                        return ToolAskAnswer(text=raw, tokens_used=tokens, used=used,
                                             rounds=rounds, tool_trace=trace)
                    envelope = _valid_ask_envelope(raw) if not calls else None
                    if narration_selection is not None and narration_original is not None:
                        candidate = json.loads(envelope) if envelope is not None else {}
                        same_selection = (
                            candidate.get("reply_kind") == "outfit"
                            and _narration_positions(candidate.get("referenced_items"), trace) is not None
                            and set(candidate["referenced_items"]) == set(narration_selection)
                        )
                        issue = (
                            verified_narration_issue(
                                candidate.get("answer"), set(narration_selection),
                                style_evidence=_narration_style_evidence(narration_selection, trace),
                            )
                            if same_selection else "preserve the verified selection"
                        )
                        if issue is None:
                            # A repair may change only prose, not the underlying
                            # business selection or preference/delta write intent.
                            original = json.loads(narration_original)
                            original["answer"] = candidate["answer"]
                            narration_repair_succeeded = narration_repair_attempted
                            return ToolAskAnswer(
                                text=json.dumps(original, ensure_ascii=False), tokens_used=tokens,
                                used=used, rounds=rounds, tool_trace=trace,
                            )
                        if not final_repair_attempted and not over_budget and rounds < round_limit:
                            instruction = _narration_instruction(narration_selection, issue)
                            revised = [{"role": "system", "content": effective_prompt() + instruction}, *messages[1:]]
                            estimate = input_budget.estimate(input_budget.size(revised, []))
                            if max_total_tokens - tokens >= estimate + min(max_output_tokens, 512):
                                final_repair_attempted = True
                                narration_repair_attempted = True
                                messages[0] = revised[0]
                                continue
                        # The verified outfit is still useful even if the prose
                        # repair failed. Domain rechecks the IDs and renders.
                        return ToolAskAnswer(
                            text=narration_original, tokens_used=tokens, used=used,
                            rounds=rounds, tool_trace=trace,
                        )
                    if (
                        envelope is not None and self_correction and scheduled_design and optional_setup
                        and not verified and json.loads(envelope).get("reply_kind") == "outfit"
                    ):
                        # A second premature answer is not a usable result.
                        # The domain still performs its own verification at commit.
                        return ToolAskAnswer(
                            text="{}", tokens_used=tokens, used=used, rounds=rounds,
                            tool_trace=trace, failure_reason="unverified_outfit",
                        )
                    if envelope is not None:
                        if over_budget:
                            logger.warning(
                                "ask.tool_loop.final_over_budget",
                                budget_tokens=max_total_tokens,
                                actual_tokens=tokens,
                                rounds=rounds,
                            )
                        return ToolAskAnswer(text=envelope, tokens_used=tokens, used=used,
                                             rounds=rounds, tool_trace=trace)
                    invalid_final_count += 1
                    if (
                        not over_budget and not final_repair_attempted and not setup_required()
                        and rounds < round_limit
                    ):
                        # Reuse the original question and evidence. This is a single
                        # bounded formatting repair within the same Run/deadline,
                        # never a tool replay or a new business admission.
                        final_repair_attempted = True
                        messages[0] = {
                            "role": "system", "content": effective_prompt()
                            + (_COMPARISON_FINAL if comparison_ready else "") + _FINAL_JSON_REPAIR,
                        }
                        continue
                    # Nonempty invalid sentinel reaches the existing domain
                    # suppression path without triggering a second fallback ask.
                    return ToolAskAnswer(text="{}", tokens_used=tokens, used=used,
                                         rounds=rounds, tool_trace=trace, failure_reason="invalid_output")
                calls = calls[:_MAX_TOOL_CALLS_PER_ROUND]
                messages.append(
                    {"role": "assistant", "content": "" if scheduled_design else message.get("content") or "",
                     "tool_calls": calls}
                )
                validation_failed = False
                only_successful_reads = bool(calls)
                only_unavailable = bool(calls)
                new_evidence = False
                for call in calls:
                    function = call.get("function") or {}
                    name = str(function.get("name") or "")
                    if optional_setup and name == setup_tool and name in offered_names:
                        setup_attempted = True
                    limit = max_successful_calls.get(name)
                    limit_reached = (limit is not None and successful_calls.get(name, 0) >= limit) or (
                        weather_required and name == "get_weather" and weather_attempted
                    )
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
                            if weather_required and name == "get_weather":
                                weather_attempted = True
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
                            weather_required = contextual_design and result.content.get("weather_required") is True
                            weather_attempted = False
                            weather_satisfied = False
                            verified = False
                            comparison_ready = False
                            evidence_seen.clear()
                            candidate_probe_ready = scheduled_design and _has_candidate_probe(result.content)
                            probe = result.content.get("candidate_probe")
                            candidate_probe_sampled = (
                                strict_candidate_replay and candidate_probe_ready and isinstance(probe, dict)
                                and probe.get("sampled") is True
                            )
                            if candidate_probe_sampled:
                                max_successful_calls.setdefault("search_wardrobe", 1)
                            sampled_exploration_offered = False
                            probe_check_offered = False
                        elif weather_required and name == "get_weather":
                            weather_satisfied = True
                        elif name == outfit_check and _has_verified_comparison(result.content):
                            comparison_ready = True
                            verified = True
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
                    call_id = call.get("id")
                    if not isinstance(call_id, str) or not call_id:
                        raise ProviderRequestLedgerError("provider tool call ID is missing")
                    tool_spec = next((tool for tool in tools if tool.name == name), None)
                    replay_policy = tool_spec.replay_policy if tool_spec is not None else "fail_closed"
                    await record_provider_tool_receipt(
                        identity.request_attempt_id,
                        call_id=call_id,
                        receipt=_tool_receipt(name, result, replay_policy),
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": tool_message_content(result.content),
                        }
                    )
                    phase = "provider"
                await complete_provider_tool_round(identity.request_attempt_id)
                if selected_action := domain_selection():
                    return selected_action
                if weather_required and offered_names == {"get_weather"} and not weather_satisfied:
                    return ToolAskAnswer(
                        text="", tokens_used=tokens, used=used, rounds=rounds,
                        tool_trace=trace, failure_reason="weather_context_unavailable",
                    )
                if scheduled_design and setup_required():
                    setup_failed_rounds += 1
                    if setup_failed_rounds >= 2:
                        return ToolAskAnswer(
                            text="", tokens_used=tokens, used=used, rounds=rounds,
                            tool_trace=trace, failure_reason="design_setup_rejected",
                        )
                unavailable_only_rounds = unavailable_only_rounds + 1 if only_unavailable else 0
                if (unavailable_only_rounds >= 2 and setup_done
                        and verification_tool is None and outfit_check is None):
                    # A provider ignoring the advertised capability set must
                    # not spend the rest of the turn retrying impossible calls.
                    round_limit = min(round_limit, rounds + 1)
                if (not scheduled_design and validation_failed and verification_tool is not None and not verified
                        and rounds == round_limit - 1 and not repair_used):
                    # A rejected mandatory verification still gets its original
                    # one bounded repair opportunity after shortening the read loop.
                    round_limit += 1
                    repair_used = True
                if only_successful_reads and not new_evidence and not setup_required() and not verified:
                    # The model got valid replies but learned nothing new. Reserve
                    # one check (mandatory for designs, optional otherwise) if
                    # budget remains, then finish without tools. Domain validation
                    # still suppresses any unverified complete outfit.
                    no_progress_stop = True
                    if (verification_tool or outfit_check) and setup_done and rounds + 1 < round_limit:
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
            f"{provider}_llm_ask_with_tools_failed", error_type=type(exc).__name__, rounds=rounds,
            execution_id=current_provider_correlation_id(),
            provider_request_id=provider_request_id(response) if phase == "provider" else None,
        )
        reason = "provider_error" if phase == "provider" else "tool_error"
        if isinstance(exc, TimeoutError):
            reason = "deadline_exceeded"
        elif isinstance(exc, httpx.TimeoutException):
            reason = "provider_timeout" if phase == "provider" else "tool_timeout"
        if weather_required and not weather_satisfied:
            reason = "weather_context_unavailable"
        if narration_original is not None and narration_repair_attempted and phase == "provider":
            return ToolAskAnswer(
                text=narration_original, tokens_used=tokens, used=used,
                rounds=rounds, tool_trace=trace,
            )
        return ToolAskAnswer(
            # A native Responses failure may follow a billable dispatch or
            # refusal. Do not escape into a fresh plain Ask generation.
            text="{}" if reason != "weather_context_unavailable" and (
                final_repair_attempted or (codec is not None and json_mode)
            ) else "",
            tokens_used=tokens, used=used,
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
                    final_repair_attempted=final_repair_attempted,
                    scheduled_design=scheduled_design, planned_verification_rounds=scheduled_checks,
                    repeated_verification_stop=repeated_rejection_stop, reserved_final_round=reserved_final_round,
                    narration_repair_attempted=narration_repair_attempted,
                    narration_repair_succeeded=narration_repair_succeeded,
                    outfit_execution_continued=continuation_used)


def _extract_usage(data: dict[str, Any]) -> tuple[int, int, int]:
    """Return provider-reported (total, prompt, completion) token counts."""
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0, 0, 0

    def count(key: str) -> int:
        value = usage.get(key)
        return value if type(value) is int and value >= 0 else 0

    prompt = count("prompt_tokens") or count("input_tokens")
    completion = count("completion_tokens") or count("output_tokens")
    total = count("total_tokens") or prompt + completion
    return total, prompt, completion


def _extract_total_tokens(data: dict[str, Any]) -> int:
    return _extract_usage(data)[0]
