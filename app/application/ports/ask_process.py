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
    available = True

    async def bounded(kind: str, content: dict[str, Any]) -> None:
        nonlocal available
        if not available:
            return
        try:
            async with asyncio.timeout(2):
                await observer(kind, content)
        except Exception as exc:
            # Stop adding timeouts to an already contended Run. Only optional
            # live evidence is disabled; committed decision evidence remains.
            available = False
            _logger.warning("Ask public process observation unavailable: %s", type(exc).__name__)

    token = _observer.set(bounded)
    try:
        yield
    finally:
        _observer.reset(token)


async def report_ask_process(kind: str, content: dict[str, Any]) -> None:
    observer = _observer.get()
    if observer is not None:
        await observer(kind, content)
