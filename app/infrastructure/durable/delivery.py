"""Redis Streams wake up subscribers. Every delivered payload comes from PostgreSQL."""

import argparse
import asyncio
import hashlib
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.durable import ledger_telemetry as otel
from app.infrastructure.durable.ledger import LedgerEvent, cursor_bounds, read_page, set_tenant

log = structlog.get_logger(__name__)
_MAX_ATTEMPTS = 12


def stream_key(tenant_id: UUID, thread_id: str, thread_generation: UUID) -> str:
    return f"durable:1:{tenant_id}:{hashlib.sha256(thread_id.encode()).hexdigest()}:{thread_generation}"


@dataclass(frozen=True)
class DispatchLease:
    tenant_id: UUID
    thread_id: str
    seq_id: int
    owner: str
    token: int
    attempts: int
    thread_generation: UUID


async def _claim(factory: async_sessionmaker[AsyncSession], owner: str, tenant_id: UUID | None) -> DispatchLease | None:
    async with factory.begin() as session:
        if tenant_id is not None:
            await set_tenant(session, tenant_id)
        row = (await session.execute(text("""
            WITH target AS (
                SELECT d.tenant_id,d.thread_id,t.thread_generation
                FROM agent_thread_dispatch_state d JOIN agent_event_outbox o
                    ON (o.tenant_id,o.thread_id,o.seq_id)=(d.tenant_id,d.thread_id,d.last_dispatched_seq+1)
                JOIN agent_threads t ON (d.tenant_id,d.thread_id)=(t.tenant_id,t.thread_id) AND t.status='active'
                WHERE (CAST(:tenant AS uuid) IS NULL OR d.tenant_id=:tenant)
                  AND o.dispatch_status IN ('pending','retry') AND o.next_attempt_at<=clock_timestamp()
                  AND (d.lease_until IS NULL OR d.lease_until<=clock_timestamp())
                ORDER BY o.next_attempt_at,o.created_at
                LIMIT 1 FOR UPDATE OF d SKIP LOCKED
            ), claimed AS (
                UPDATE agent_thread_dispatch_state d SET lease_owner=:owner,
                   lease_until=clock_timestamp()+interval '15 seconds', fencing_token=fencing_token+1,
                   updated_at=clock_timestamp()
                FROM target t WHERE (d.tenant_id,d.thread_id)=(t.tenant_id,t.thread_id)
                RETURNING d.tenant_id,d.thread_id,d.last_dispatched_seq+1 AS seq,d.fencing_token,d.lease_until,
                          t.thread_generation
            )
            UPDATE agent_event_outbox o SET attempts=o.attempts+1, locked_by=:owner, locked_until=c.lease_until
            FROM claimed c WHERE (o.tenant_id,o.thread_id,o.seq_id)=(c.tenant_id,c.thread_id,c.seq)
            RETURNING c.tenant_id,c.thread_id,o.seq_id,c.fencing_token,o.attempts,c.thread_generation
        """), {"tenant": tenant_id, "owner": owner})).first()
        if row is None:
            return None
        return DispatchLease(row.tenant_id, row.thread_id, row.seq_id, owner, row.fencing_token, row.attempts,
                             row.thread_generation)


async def _publish(redis: Redis, lease: DispatchLease) -> None:
    key = stream_key(lease.tenant_id, lease.thread_id, lease.thread_generation)
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.xadd(key, {"seq": str(lease.seq_id)}, id=f"{lease.seq_id}-0", maxlen=4096, approximate=True)
            # New writes from an obsolete publisher expire even if that
            # process dies immediately after Redis acknowledges the append.
            pipe.expire(key, 86400)
            await pipe.execute()
    except ResponseError:
        # A previous claimant may have published before dying. An older or repeated ID cannot enter the stream.
        tail = await redis.xrevrange(key, count=1)
        if not tail:
            raise
        message_id = tail[0][0]
        if isinstance(message_id, bytes):
            message_id = message_id.decode("ascii")
        if int(message_id.split("-", 1)[0]) < lease.seq_id:
            raise


async def _finish(factory: async_sessionmaker[AsyncSession], lease: DispatchLease, failure: str | None) -> bool:
    args = {"tenant": lease.tenant_id, "thread": lease.thread_id, "owner": lease.owner, "token": lease.token,
            "seq": lease.seq_id, "error": failure, "generation": lease.thread_generation,
            "status": "dispatched" if failure is None else "dead" if lease.attempts >= _MAX_ATTEMPTS else "retry",
            "delay": min(2 ** min(lease.attempts, 8), 240)}
    async with factory.begin() as session:
        await set_tenant(session, lease.tenant_id)
        owned = (await session.execute(text("""
            UPDATE agent_thread_dispatch_state SET lease_owner=NULL,lease_until=NULL,updated_at=clock_timestamp(),
                last_dispatched_seq=CASE WHEN CAST(:error AS text) IS NULL THEN :seq ELSE last_dispatched_seq END
            WHERE tenant_id=:tenant AND thread_id=:thread AND lease_owner=:owner AND fencing_token=:token
              AND lease_until>clock_timestamp() AND last_dispatched_seq+1=:seq
              AND EXISTS (SELECT 1 FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread
                          AND thread_generation=:generation AND status='active')
            RETURNING fencing_token
        """), args)).first()
        if owned is None:
            return False
        await session.execute(text("""
            UPDATE agent_event_outbox SET dispatch_status=:status, locked_by=NULL, locked_until=NULL,
                dispatched_at=CASE WHEN CAST(:error AS text) IS NULL THEN clock_timestamp() END,
                last_error=:error, next_attempt_at=clock_timestamp()+CAST(:delay AS integer)*interval '1 second'
            WHERE tenant_id=:tenant AND thread_id=:thread AND seq_id=:seq
        """), args)
    otel.dispatch_count.add(1, {"outcome": str(args["status"])})
    if args["status"] == "dead":
        log.error("durable.dispatch.dead", tenant=str(lease.tenant_id), seq=lease.seq_id, error=failure)
    return True


@otel.tracer.start_as_current_span("durable.outbox.dispatch", record_exception=False, set_status_on_exception=False)
async def dispatch_one(
    factory: async_sessionmaker[AsyncSession], redis: Redis, owner: str, *, tenant_id: UUID | None = None,
) -> bool:
    lease = await _claim(factory, owner, tenant_id)
    if lease is None:
        return False
    failure = None
    try:
        async with asyncio.timeout(5):
            await _publish(redis, lease)
    except (TimeoutError, RedisError) as exc:
        failure = type(exc).__name__
    await _finish(factory, lease, failure)
    return True


async def redrive_dead_head(
    factory: async_sessionmaker[AsyncSession], tenant: UUID, thread: str, generation: UUID, seq: int,
) -> bool:
    """Allow one new publish attempt after an operator repairs the delivery dependency."""
    async with factory.begin() as session:
        await set_tenant(session, tenant)
        value = await session.scalar(text("""
            UPDATE agent_event_outbox o SET dispatch_status='retry',next_attempt_at=clock_timestamp()
            FROM agent_threads t JOIN agent_thread_dispatch_state d USING (tenant_id,thread_id)
            WHERE (o.tenant_id,o.thread_id)=(t.tenant_id,t.thread_id)
              AND t.tenant_id=:tenant AND t.thread_id=:thread AND t.thread_generation=:generation
              AND t.status='active' AND d.last_dispatched_seq+1=:seq AND o.seq_id=:seq AND o.dispatch_status='dead'
            RETURNING o.seq_id
        """), {"tenant": tenant, "thread": thread, "generation": generation, "seq": seq})
    if value is not None:
        otel.dispatch_count.add(1, {"outcome": "redriven"})
        log.info("durable.dispatch.redriven", tenant=str(tenant), seq=seq)
        return True
    return False


async def subscribe(
    factory: async_sessionmaker[AsyncSession], redis: Redis | None, tenant_id: UUID, thread_id: str, after_seq: int,
    *, thread_generation: UUID | None = None,
) -> AsyncGenerator[LedgerEvent, None]:
    cursor = after_seq
    if thread_generation is None:
        async with factory() as session:
            _, thread_generation = await cursor_bounds(session, tenant_id, thread_id, cursor)
    key = stream_key(tenant_id, thread_id, thread_generation)
    while True:
        async with factory() as session:
            events = await read_page(session, tenant_id, thread_id, cursor, thread_generation=thread_generation)
        if events:
            otel.delivery_pages.record(len(events))
            # Stored event timestamp is transaction time. This also includes historical catch-up.
            otel.delivery_age.record(max(0.0, (datetime.now(UTC) - events[-1].created_at).total_seconds()))
        for event in events:
            yield event
            cursor = event.seq_id
        if events:
            continue
        if redis is None:
            await asyncio.sleep(0.5)
            continue
        # An explicit stream ID registers the read position even when XADD wins the catch-up/XREAD race.
        # XREAD's result is only a wake-up. Ledger high water is sampled again on wake, timeout or eviction.
        try:
            async with asyncio.timeout(1.5):
                await redis.xread({key: f"{cursor}-0"}, block=750, count=1)
        except (TimeoutError, RedisError):
            otel.redis_fallback.add(1)
            await asyncio.sleep(0.25)


async def run_dispatcher() -> None:
    from app.infrastructure.cache.client import close_redis_client, get_redis_client
    from app.infrastructure.persistence.session import AsyncSessionLocal

    owner = str(uuid4())
    try:
        while True:
            if not await dispatch_one(AsyncSessionLocal, get_redis_client(), owner):
                await asyncio.sleep(0.05)
    finally:
        await close_redis_client()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action")
    redrive = sub.add_parser("redrive", help="Retry one repaired Thread's dead Outbox head")
    redrive.add_argument("--tenant", type=UUID, required=True)
    redrive.add_argument("--thread", required=True)
    redrive.add_argument("--generation", type=UUID, required=True)
    redrive.add_argument("--seq", type=int, required=True)
    options = parser.parse_args()
    if options.action == "redrive":
        from app.infrastructure.persistence.session import AsyncSessionLocal

        success = asyncio.run(redrive_dead_head(AsyncSessionLocal, options.tenant, options.thread,
                                                options.generation, options.seq))
        print("retry" if success else "unchanged")
    else:
        asyncio.run(run_dispatcher())
