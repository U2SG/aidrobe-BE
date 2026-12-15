"""Bounded worker DB lanes: long Ask transactions cannot exhaust their own journal pool."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config.settings import Settings


@dataclass(frozen=True)
class AskDatabaseLanes:
    decision: async_sessionmaker[AsyncSession]
    evidence: async_sessionmaker[AsyncSession]


def _engine(settings: Settings, *, lane: str, size: int) -> AsyncEngine:
    # Per-process caps, never unbounded overflow. PostgreSQL lock waits are
    # bounded on both lanes; provider deadlines still govern the model calls.
    server_settings = {
        "application_name": f"aidrobe-ask-{lane}",
        "lock_timeout": str(settings.DURABLE_ASK_DB_LOCK_TIMEOUT_MS),
    }
    if lane == "evidence":
        server_settings["statement_timeout"] = "10000"
    else:
        server_settings["statement_timeout"] = "30000"
        # The workflow already bounds a decision Activity to four minutes.
        # A stranded transaction must not pin rows after that deadline.
        server_settings["idle_in_transaction_session_timeout"] = "240000"
    return create_async_engine(
        settings.DATABASE_URL, pool_pre_ping=True, pool_size=size, max_overflow=0,
        pool_timeout=5, connect_args={"server_settings": server_settings},
    )


@asynccontextmanager
async def ask_database_lanes(settings: Settings) -> AsyncIterator[AskDatabaseLanes]:
    decision = _engine(settings, lane="decision", size=settings.DURABLE_ASK_DECISION_CONNECTIONS)
    evidence = _engine(settings, lane="evidence", size=settings.DURABLE_ASK_EVIDENCE_CONNECTIONS)
    try:
        yield AskDatabaseLanes(
            async_sessionmaker(decision, expire_on_commit=False),
            async_sessionmaker(evidence, expire_on_commit=False),
        )
    finally:
        await evidence.dispose()
        await decision.dispose()
