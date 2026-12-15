"""Async context for Durable Ask provider correlation and request journaling."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass
from typing import Any, Protocol
from uuid import UUID

DESIGNER_SCHEDULER_POLICY_VERSION = "designer-agent-runtime/2"
DESIGNER_CANDIDATE_POLICY_VERSION = "designer-agent-runtime/3"
DESIGNER_CONTEXT_POLICY_VERSION = "designer-agent-runtime/4"
DESIGNER_DESCRIPTION_POLICY_VERSION = "designer-agent-runtime/5"
DESIGNER_DATE_POLICY_VERSION = "designer-agent-runtime/6"
ASK_TRIP_POLICY_VERSION = "designer-agent-runtime/7"
UNIFIED_ASK_POLICY_VERSION = "designer-agent-runtime/8"
COMPACT_ASK_POLICY_VERSION = "designer-agent-runtime/9"
SCOPED_ASK_POLICY_VERSION = "designer-agent-runtime/10"
EFFICIENT_ASK_POLICY_VERSION = "designer-agent-runtime/11"
GROUNDED_LOOKUP_POLICY_VERSION = "designer-agent-runtime/12"
GROUNDED_OUTFIT_POLICY_VERSION = "designer-agent-runtime/13"
RANKED_OUTFIT_POLICY_VERSION = "designer-agent-runtime/14"
CONVERSATIONAL_TRIP_POLICY_VERSION = "designer-agent-runtime/15"
QUALITY_EXECUTION_POLICY_VERSION = "designer-agent-runtime/16"
NARRATIVE_EXECUTION_POLICY_VERSION = "designer-agent-runtime/17"
STYLE_EVIDENCE_POLICY_VERSION = "designer-agent-runtime/18"
SELF_CORRECTION_POLICY_VERSION = "designer-agent-runtime/19"
AGENT_ROUTING_POLICY_VERSION = "designer-agent-runtime/20"
SELF_CORRECTION_POLICY_VERSIONS = frozenset({SELF_CORRECTION_POLICY_VERSION, AGENT_ROUTING_POLICY_VERSION})
STYLE_EVIDENCE_POLICY_VERSIONS = SELF_CORRECTION_POLICY_VERSIONS | {STYLE_EVIDENCE_POLICY_VERSION}
NARRATIVE_EXECUTION_POLICY_VERSIONS = STYLE_EVIDENCE_POLICY_VERSIONS | {NARRATIVE_EXECUTION_POLICY_VERSION}
QUALITY_EXECUTION_POLICY_VERSIONS = NARRATIVE_EXECUTION_POLICY_VERSIONS | {QUALITY_EXECUTION_POLICY_VERSION}
CONVERSATIONAL_TRIP_POLICY_VERSIONS = QUALITY_EXECUTION_POLICY_VERSIONS | {CONVERSATIONAL_TRIP_POLICY_VERSION}
RANKED_OUTFIT_POLICY_VERSIONS = CONVERSATIONAL_TRIP_POLICY_VERSIONS | {RANKED_OUTFIT_POLICY_VERSION}
GROUNDED_OUTFIT_POLICY_VERSIONS = RANKED_OUTFIT_POLICY_VERSIONS | {GROUNDED_OUTFIT_POLICY_VERSION}
GROUNDED_LOOKUP_POLICY_VERSIONS = GROUNDED_OUTFIT_POLICY_VERSIONS | {GROUNDED_LOOKUP_POLICY_VERSION}
EFFICIENT_ASK_POLICY_VERSIONS = GROUNDED_LOOKUP_POLICY_VERSIONS | {EFFICIENT_ASK_POLICY_VERSION}
SCOPED_ASK_POLICY_VERSIONS = EFFICIENT_ASK_POLICY_VERSIONS | {SCOPED_ASK_POLICY_VERSION}
COMPACT_ASK_POLICY_VERSIONS = SCOPED_ASK_POLICY_VERSIONS | {COMPACT_ASK_POLICY_VERSION}
UNIFIED_ASK_POLICY_VERSIONS = COMPACT_ASK_POLICY_VERSIONS | {UNIFIED_ASK_POLICY_VERSION}
COMPANION_POLICY_VERSIONS = UNIFIED_ASK_POLICY_VERSIONS | {ASK_TRIP_POLICY_VERSION}
DESIGNER_DATE_POLICY_VERSIONS = COMPANION_POLICY_VERSIONS | {DESIGNER_DATE_POLICY_VERSION}
DESCRIPTION_POLICY_VERSIONS = DESIGNER_DATE_POLICY_VERSIONS | {DESIGNER_DESCRIPTION_POLICY_VERSION}
WEATHER_EVIDENCE_POLICY_VERSIONS = DESCRIPTION_POLICY_VERSIONS | {DESIGNER_CONTEXT_POLICY_VERSION}
CANDIDATE_IDENTITY_POLICY_VERSIONS = WEATHER_EVIDENCE_POLICY_VERSIONS | {DESIGNER_CANDIDATE_POLICY_VERSION}
SCHEDULED_DESIGN_POLICY_VERSIONS = CANDIDATE_IDENTITY_POLICY_VERSIONS | {DESIGNER_SCHEDULER_POLICY_VERSION}
_candidate_fingerprint: ContextVar[str | None] = ContextVar("ask_candidate_fingerprint", default=None)


@contextmanager
def ask_candidate_fingerprint(value: str | None) -> Iterator[None]:
    token = _candidate_fingerprint.set(value)
    try:
        yield
    finally:
        _candidate_fingerprint.reset(token)


def current_ask_candidate_fingerprint() -> str | None:
    return _candidate_fingerprint.get()


@dataclass(frozen=True)
class AskExecutionPolicy:
    provider: str
    model: str
    route_mode: str
    route_reason: str
    complexity_score: int
    max_rounds: int
    max_total_tokens: int
    max_output_tokens_per_round: int
    timeout_seconds: float
    policy_version: str = "designer-agent-runtime/1"

    def to_payload(self) -> dict[str, Any]:
        return asdict(self)


_ask_execution_policy: ContextVar[AskExecutionPolicy | None] = ContextVar(
    "aidrobe_ask_execution_policy", default=None,
)


@contextmanager
def ask_execution_policy(policy: AskExecutionPolicy | None) -> Iterator[None]:
    token: Token[AskExecutionPolicy | None] = _ask_execution_policy.set(policy)
    try:
        yield
    finally:
        _ask_execution_policy.reset(token)


def current_ask_execution_policy() -> AskExecutionPolicy | None:
    return _ask_execution_policy.get()


class ProviderRequestRecorder(Protocol):
    async def started(
        self, request_attempt_id: UUID, *, provider: str, model: str, operation: str,
        client_request_id: str | None,
    ) -> None: ...

    async def response_received(
        self, request_attempt_id: UUID, *, provider_request_id: str | None, response_id: str | None,
        response_model: str | None = None, stored: bool, http_status: int, tokens_used: int,
        round_number: int | None = None, assistant_message: dict[str, Any] | None = None,
        round_status: str | None = None, prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None: ...

    async def record_tool_receipt(
        self, request_attempt_id: UUID, *, call_id: str, receipt: dict[str, Any],
    ) -> None: ...

    async def complete_tool_round(
        self, request_attempt_id: UUID,
    ) -> None: ...

    async def load_tool_rounds(self) -> list[dict[str, Any]]: ...

    async def failed(self, request_attempt_id: UUID, *, error_type: str) -> None: ...

    async def mark_retrieved(self, request_attempt_id: UUID) -> None: ...


class DesignerTaskPlanRecorder(Protocol):
    async def load_designer_task_plan(self) -> dict[str, Any] | None: ...

    async def save_designer_task_plan(self, plan: dict[str, Any]) -> None: ...


class ProviderRequestLedgerError(RuntimeError):
    """A durable provider request could not be journaled safely."""


class ToolReplayUnsafe(ProviderRequestLedgerError):
    """A checkpoint contains a tool whose effects cannot be safely replayed."""


_provider_correlation_id: ContextVar[str | None] = ContextVar(
    "aidrobe_provider_correlation_id", default=None,
)
_provider_request_recorder: ContextVar[ProviderRequestRecorder | None] = ContextVar(
    "aidrobe_provider_request_recorder", default=None,
)
_designer_task_plan_recorder: ContextVar[DesignerTaskPlanRecorder | None] = ContextVar(
    "aidrobe_designer_task_plan_recorder", default=None,
)


@contextmanager
def designer_task_plan_recording(recorder: DesignerTaskPlanRecorder | None) -> Iterator[None]:
    token: Token[DesignerTaskPlanRecorder | None] = _designer_task_plan_recorder.set(recorder)
    try:
        yield
    finally:
        _designer_task_plan_recorder.reset(token)


async def load_designer_task_plan() -> dict[str, Any] | None:
    recorder = _designer_task_plan_recorder.get()
    if recorder is None:
        return None
    try:
        return await recorder.load_designer_task_plan()
    except Exception as exc:
        raise ToolReplayUnsafe("pinned Designer task plan could not be loaded safely") from exc


async def record_designer_task_plan(plan: dict[str, Any]) -> None:
    recorder = _designer_task_plan_recorder.get()
    if recorder is None:
        return
    try:
        await recorder.save_designer_task_plan(plan)
    except Exception as exc:
        raise ToolReplayUnsafe("Designer task plan could not be pinned to the Durable Run") from exc


@contextmanager
def provider_correlation(execution_id: str | None) -> Iterator[None]:
    value = execution_id.strip() if isinstance(execution_id, str) else None
    token: Token[str | None] = _provider_correlation_id.set(value or None)
    try:
        yield
    finally:
        _provider_correlation_id.reset(token)


@contextmanager
def provider_request_recording(recorder: ProviderRequestRecorder | None) -> Iterator[None]:
    token: Token[ProviderRequestRecorder | None] = _provider_request_recorder.set(recorder)
    try:
        yield
    finally:
        _provider_request_recorder.reset(token)


def current_provider_correlation_id() -> str | None:
    return _provider_correlation_id.get()


async def record_provider_request_started(
    request_attempt_id: UUID | None, *, provider: str, model: str, operation: str,
    client_request_id: str | None,
) -> None:
    recorder = _provider_request_recorder.get()
    if recorder is None or request_attempt_id is None:
        return
    try:
        await recorder.started(
            request_attempt_id, provider=provider, model=model, operation=operation,
            client_request_id=client_request_id,
        )
    except Exception as exc:
        raise ProviderRequestLedgerError("provider request intent could not be persisted") from exc


async def record_provider_response_received(
    request_attempt_id: UUID | None, *, provider_request_id: str | None, response_id: str | None,
    response_model: str | None = None, stored: bool, http_status: int, tokens_used: int,
    round_number: int | None = None, assistant_message: dict[str, Any] | None = None,
    round_status: str | None = None, prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> None:
    recorder = _provider_request_recorder.get()
    if recorder is None or request_attempt_id is None:
        return
    try:
        extra: dict[str, Any] = {}
        if round_number is not None:
            extra["round_number"] = round_number
        if assistant_message is not None:
            extra["assistant_message"] = assistant_message
        if round_status is not None:
            extra["round_status"] = round_status
        if prompt_tokens is not None:
            extra["prompt_tokens"] = prompt_tokens
        if completion_tokens is not None:
            extra["completion_tokens"] = completion_tokens
        await recorder.response_received(
            request_attempt_id, provider_request_id=provider_request_id, response_id=response_id,
            response_model=response_model, stored=stored, http_status=http_status, tokens_used=tokens_used,
            **extra,
        )
    except Exception as exc:
        raise ProviderRequestLedgerError("provider response receipt could not be persisted") from exc


async def record_provider_tool_receipt(
    request_attempt_id: UUID | None, *, call_id: str, receipt: dict[str, Any],
) -> None:
    recorder = _provider_request_recorder.get()
    if recorder is None or request_attempt_id is None:
        return
    try:
        await recorder.record_tool_receipt(request_attempt_id, call_id=call_id, receipt=receipt)
    except Exception as exc:
        raise ProviderRequestLedgerError("provider tool receipt could not be checkpointed") from exc


async def complete_provider_tool_round(request_attempt_id: UUID | None) -> None:
    recorder = _provider_request_recorder.get()
    if recorder is None or request_attempt_id is None:
        return
    try:
        await recorder.complete_tool_round(request_attempt_id)
    except Exception as exc:
        raise ProviderRequestLedgerError("provider tool round could not be checkpointed") from exc


async def load_provider_tool_rounds() -> list[dict[str, Any]]:
    recorder = _provider_request_recorder.get()
    if recorder is None:
        return []
    try:
        return await recorder.load_tool_rounds()
    except Exception as exc:
        raise ProviderRequestLedgerError("provider tool rounds could not be loaded safely") from exc


async def record_provider_request_failed(request_attempt_id: UUID | None, *, error_type: str) -> None:
    recorder = _provider_request_recorder.get()
    if recorder is None or request_attempt_id is None:
        return
    try:
        await recorder.failed(request_attempt_id, error_type=error_type)
    except Exception:
        # The original provider error remains authoritative. A still-dispatching
        # ledger row is deliberately treated as ambiguous during recovery.
        return
