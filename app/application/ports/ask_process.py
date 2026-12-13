"""Optional, bounded observer for user-facing Ask decision evidence."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_logger = logging.getLogger(__name__)
_observer: ContextVar[Callable[[str, dict[str, Any]], Awaitable[None]] | None] = ContextVar(
    "ask_public_process_observer", default=None,
)


@contextmanager
def observe_ask_process(observer: Callable[[str, dict[str, Any]], Awaitable[None]]) -> Iterator[None]:
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


async def report_ask_process(kind: str, content: dict[str, Any]) -> None:
    observer = _observer.get()
    if observer is None:
        return
    try:
        async with asyncio.timeout(2):
            await observer(kind, content)
    except Exception as exc:
        # Optional presentation evidence must not fail the business decision
        # or expose request / provider contents through the logs.
        _logger.warning("Ask public process observation unavailable: %s", type(exc).__name__)
