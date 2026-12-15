"""Scope interruptible Ask tool reads to the worker's bounded evidence lane."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncSession

_tool_reads: ContextVar[Callable[[], AsyncSession] | None] = ContextVar(
    "ask_tool_read_factory", default=None,
)


@contextmanager
def ask_tool_read_scope(factory: Callable[[], AsyncSession]) -> Iterator[None]:
    token = _tool_reads.set(factory)
    try:
        yield
    finally:
        _tool_reads.reset(token)


def current_ask_tool_read_factory() -> Callable[[], AsyncSession] | None:
    return _tool_reads.get()
