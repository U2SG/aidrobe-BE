from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable


@dataclass(frozen=True)
class LlmAnswer:
    """Result of a free-form LLM ask. `tokens_used` is the provider-reported
    (or estimated) total token count, recorded for cost-guard accounting."""

    text: str
    tokens_used: int


@dataclass(frozen=True)
class TextChunk:
    """Offset in Unicode code points within one provider response."""

    offset: int
    text: str
    total_tokens: int | None = None


class ProviderStreamError(Exception):
    """Incomplete or invalid provider stream. Never expose provider payloads."""


class ProviderResponseUnavailable(RuntimeError):
    """A provider cannot return the previously completed response."""


class ProviderResponseRetryable(RuntimeError):
    """A read-only provider response retrieval failed transiently."""


@runtime_checkable
class LlmResponseRetrievalPort(Protocol):
    async def retrieve_response(
        self, response_id: str, *, expected_model: str | None = None,
    ) -> LlmAnswer:
        """Retrieve one exact completed response without issuing a new model call."""
        ...


@runtime_checkable
class StreamingLlm(Protocol):
    @property
    def stream_available(self) -> bool: ...

    def stream_text(self, instructions: str, text: str) -> AsyncGenerator[TextChunk, None]:
        """Pull one response at a time. aclose releases the upstream HTTP stream."""
        ...


class LlmPort(Protocol):
    async def polish_reason(self, prompt: str) -> str: ...

    async def ask(
        self, system_prompt: str, question: str, *, json_mode: bool = False
    ) -> LlmAnswer:
        """Answer a free-form styling question. `system_prompt` carries the
        already-sanitized wardrobe context; `question` is the user's prompt.
        When `json_mode` is set, the provider is constrained to emit a JSON
        object (used for structured `{answer, referenced_items}` output).
        Implementations with no key configured return an empty `text` so the
        caller can degrade to a 503."""
        ...


@dataclass(frozen=True)
class ToolSpec:
    """A function the model may call during an Ask turn (OpenAI tool format)."""

    name: str
    description: str
    # JSON Schema for the arguments object.
    parameters: Mapping[str, Any]
    stage: Literal["setup", "verification"] | None = None
    # Successful calls per Ask turn. None preserves the provider's normal
    # multi-call behavior; a bounded read tool disappears after this many
    # successful executions. Failed reads remain retryable.
    max_successful_calls: int | None = None
    # Recovery is opt-in. Only pure reads and deterministic in-memory rebuilds
    # may be re-executed; side-effecting tools fail closed until they expose receipts.
    replay_policy: Literal["reexecute", "fail_closed"] = "fail_closed"
    # Internal scheduling only; never part of the client-visible tool schema.
    setup_optional: bool = False

    def __post_init__(self) -> None:
        if self.max_successful_calls is not None and (
            type(self.max_successful_calls) is not int or self.max_successful_calls < 1
        ):
            raise ValueError("max_successful_calls must be a positive integer or None")
        if self.setup_optional and self.stage != "setup":
            raise ValueError("only a setup tool can be optional")
        if self.replay_policy not in {"reexecute", "fail_closed"}:
            raise ValueError("replay_policy must be reexecute or fail_closed")


@dataclass(frozen=True)
class ToolResult:
    """What a tool returns: `content` goes back to the model (JSON-serialisable),
    `summary` is the one-line, user-facing note ("看了明天的天气：小雨 14°")."""

    content: Any
    summary: str
    # Internal hint only: an authenticated turn-local read was reused.
    # Neither provider tool messages nor public API schemas serialize this flag.
    cache_hit: bool = False
    # Private position-map identity for replay, not provider/public content.
    replay_context_sha256: str | None = None


@dataclass(frozen=True)
class ToolUse:
    tool: str
    summary: str


@dataclass(frozen=True)
class ToolTrace:
    tool: str
    arguments: dict[str, Any]
    result: dict[str, Any]
    status: str
    duration_ms: int


@dataclass(frozen=True)
class ToolAskAnswer(LlmAnswer):
    used: list[ToolUse] = field(default_factory=list)
    rounds: int = 1
    tool_trace: list[ToolTrace] = field(default_factory=list)
    failure_reason: str | None = None


ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[ToolResult]]


@runtime_checkable
class ToolCallingLlm(Protocol):
    """Providers that can run a multi-round tool-calling turn."""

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
        """Let the model call `tools` (executed by `execute`) for up to
        `max_rounds` model calls, then return its final answer. The last round
        offers no tools, so the model must answer with what it has. Tokens are
        summed over every round; `used` lists each executed tool in order.
        A provider error returns empty `text`, like `ask`."""
        ...
