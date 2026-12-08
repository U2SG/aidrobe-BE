"""Async request context shared by Durable Ask and provider adapters."""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

_provider_correlation_id: ContextVar[str | None] = ContextVar(
    "aidrobe_provider_correlation_id", default=None,
)


@contextmanager
def provider_correlation(execution_id: str | None) -> Iterator[None]:
    value = execution_id.strip() if isinstance(execution_id, str) else None
    token: Token[str | None] = _provider_correlation_id.set(value or None)
    try:
        yield
    finally:
        _provider_correlation_id.reset(token)


def current_provider_correlation_id() -> str | None:
    return _provider_correlation_id.get()
