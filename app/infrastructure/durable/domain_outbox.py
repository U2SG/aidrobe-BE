"""Relay verified Aidrobe receipts from an independently committed source database."""

import argparse
import asyncio
import hashlib
import os
from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.application.durable.control import Refusal
from app.application.durable.projections import validate_projection
from app.infrastructure.durable.domain_inbox import ingest_receipt
from app.infrastructure.durable.domain_sync import ensure_sync_run
from app.infrastructure.durable.ledger import canonical_bytes, set_tenant


def _digest(thread: str, generation: UUID, state: dict[str, Any]) -> bytes:
    return hashlib.sha256(canonical_bytes([thread, str(generation), state])).digest()


async def enqueue_receipt(
    source: AsyncSession, tenant: UUID, thread: str, generation: UUID, delivery_run: str | None, epoch: int,
    receipt_id: str, state: dict[str, Any],
) -> None:
    """Called by the trusted domain writer before committing its own domain transaction."""
    projection = validate_projection(state)
    commit = projection["com.example.durable"].get("domain_commit")
    if not commit or not receipt_id or len(receipt_id.encode("utf-8")) > 512 or epoch < 0:
        raise ValueError("invalid source receipt")
    args = {"tenant": tenant, "thread": thread, "generation": generation, "run": delivery_run, "epoch": epoch,
            "receipt": receipt_id, "commit": UUID(commit["id"]), "projection": canonical_bytes(projection).decode(),
            "digest": _digest(thread, generation, projection)}
    await set_tenant(source, tenant)
    # Commit order on the same Thread must match identity allocation, even
    # when two independent source transactions overlap before committing.
    await source.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": canonical_bytes(["durable.source", str(tenant), "aidrobe", thread, str(generation)]).decode(),
    })
    await source.execute(text("""
        INSERT INTO durable_domain_outbox(tenant_id,product_code,receipt_id,thread_id,thread_generation,
            epoch,delivery_run,domain_commit_id,projection,payload_sha256)
        VALUES (:tenant,'aidrobe',:receipt,:thread,:generation,:epoch,:run,:commit,CAST(:projection AS jsonb),:digest)
        ON CONFLICT (tenant_id,product_code,receipt_id) DO NOTHING
    """), args)
    saved = await source.scalar(text("""
        SELECT payload_sha256 FROM durable_domain_outbox
        WHERE tenant_id=:tenant AND product_code='aidrobe' AND receipt_id=:receipt
    """), args)
    if saved != args["digest"]:
        raise Refusal(409, "receipt_conflict", "Source receipt ID identifies another committed change")


async def _claim(
    source: async_sessionmaker[AsyncSession], tenant: UUID, token: UUID,
) -> Mapping[str, Any] | None:
    async with source.begin() as db:
        await set_tenant(db, tenant)
        row = (await db.execute(text("""
            WITH head AS (
                SELECT q.source_seq FROM durable_domain_outbox q
                WHERE q.tenant_id=:tenant AND q.product_code='aidrobe'
                  AND ((q.status='pending' AND q.next_attempt_at<=clock_timestamp())
                    OR (q.status='delivering' AND q.lease_until<=clock_timestamp()))
                  AND NOT EXISTS (
                    SELECT 1 FROM durable_domain_outbox p
                    WHERE (p.tenant_id,p.product_code,p.thread_id,p.thread_generation)
                          =(q.tenant_id,q.product_code,q.thread_id,q.thread_generation)
                      AND p.status<>'delivered' AND p.source_seq<q.source_seq)
                ORDER BY q.source_seq LIMIT 1 FOR UPDATE OF q SKIP LOCKED
            )
            UPDATE durable_domain_outbox q SET status='delivering',lease_token=:token,
                lease_until=clock_timestamp()+interval '30 seconds',attempts=q.attempts+1
            FROM head WHERE q.source_seq=head.source_seq RETURNING q.*
        """), {"tenant": tenant, "token": token})).mappings().one_or_none()
        return dict(row) if row is not None else None


async def _finish(
    source: async_sessionmaker[AsyncSession], tenant: UUID, token: UUID, seq: int, status: str, error: str | None,
) -> bool:
    async with source.begin() as db:
        await set_tenant(db, tenant)
        return await db.scalar(text("""
            UPDATE durable_domain_outbox SET status=:status,last_error=:error,lease_token=NULL,lease_until=NULL,
              next_attempt_at=clock_timestamp()+least(attempts,60)*interval '5 seconds',
              delivered_at=CASE WHEN CAST(:status AS text)='delivered' THEN clock_timestamp() END
            WHERE tenant_id=:tenant AND product_code='aidrobe' AND source_seq=:seq
              AND status='delivering' AND lease_token=:token AND lease_until>clock_timestamp()
            RETURNING source_seq
        """), {"status": status, "tenant": tenant, "token": token, "error": error, "seq": seq}) is not None


async def relay_one(
    source: async_sessionmaker[AsyncSession], platform: async_sessionmaker[AsyncSession], tenant: UUID,
) -> str:
    token = uuid4()
    row = await _claim(source, tenant, token)
    if row is None:
        return "idle"
    error = None
    try:
        if _digest(row["thread_id"], row["thread_generation"], row["projection"]) != row["payload_sha256"]:
            raise Refusal(409, "source_digest_mismatch", "Source receipt requires reconciliation")
        async with platform.begin() as db:
            run = row["delivery_run"]
            if run is None:
                run = await ensure_sync_run(db, tenant, row["thread_id"], row["thread_generation"], row["epoch"],
                                            row["domain_commit_id"], receipt_id=row["receipt_id"])
            await ingest_receipt(db, tenant, row["thread_id"], run, row["epoch"], row["receipt_id"],
                                 row["projection"], thread_generation=row["thread_generation"])
        status = "delivered"
    except Refusal as exc:
        status, error = "needs_reconciliation", exc.code
    except ValueError:
        status, error = "needs_reconciliation", "invalid_projection"
    except (SQLAlchemyError, OSError) as exc:
        # Unknown commit acknowledgement. Re-deliver the same stable receipt;
        # the target inbox returns its existing result without a second append.
        if row["attempts"] >= 12:
            status, error = "needs_reconciliation", "delivery_unavailable"
        else:
            status, error = "pending", type(exc).__name__
    if not await _finish(source, tenant, token, row["source_seq"], status, error):
        return "lease_lost"
    return status


async def redrive_receipt(
    source: AsyncSession, tenant: UUID, receipt_id: str, *, thread: str, thread_generation: UUID,
    authoritative_state: dict[str, Any], delivery_run: str | None, epoch: int,
) -> None:
    """A trusted source reconciler must re-read the authority before re-routing the same receipt."""
    await set_tenant(source, tenant)
    digest = _digest(thread, thread_generation, validate_projection(authoritative_state))
    resumed = await source.scalar(text("""
        UPDATE durable_domain_outbox SET status='pending',delivery_run=:run,epoch=:epoch,
            last_error=NULL,next_attempt_at=clock_timestamp()
        WHERE tenant_id=:tenant AND product_code='aidrobe' AND receipt_id=:receipt AND status='needs_reconciliation'
          AND thread_id=:thread AND thread_generation=:generation AND payload_sha256=:digest
          AND last_error IN ('new_run_required','fenced','wrong_home_region','delivery_unavailable')
        RETURNING source_seq
    """), {"tenant": tenant, "receipt": receipt_id, "thread": thread, "generation": thread_generation,
           "digest": digest, "run": delivery_run, "epoch": epoch})
    if resumed is None:
        raise Refusal(409, "reconciliation_conflict", "The source or delivery preconditions changed")


async def main() -> None:
    from app.infrastructure.persistence.session import AsyncSessionLocal

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True, type=UUID)
    args = parser.parse_args()
    source = create_async_engine(os.environ["DURABLE_DOMAIN_SOURCE_DATABASE_URL"])
    try:
        print(await relay_one(async_sessionmaker(source), AsyncSessionLocal, args.tenant))
    finally:
        await source.dispose()


if __name__ == "__main__":
    asyncio.run(main())
