"""Reconcile one exact archive version for one authorized tenant per invocation."""

import argparse
import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.durable import ledger_telemetry as otel
from app.infrastructure.durable.ledger import set_tenant


async def tenant_held(session: AsyncSession, tenant_id: UUID) -> bool:
    """Fence tenant hold changes until this transaction completes, including after all Thread rows are gone."""
    await set_tenant(session, tenant_id)
    args = {"tenant": tenant_id}
    await session.execute(text("""
        INSERT INTO agent_tenant_retention (tenant_id) VALUES (:tenant) ON CONFLICT DO NOTHING
    """), args)
    return bool(await session.scalar(text("""
        SELECT legal_hold FROM agent_tenant_retention WHERE tenant_id=:tenant FOR SHARE
    """), args))


async def erase_sealed_thread(session: AsyncSession, tenant_id: UUID, authority: str) -> bool:
    """Resume one account deletion after hold release or a phased migration."""
    if await tenant_held(session, tenant_id):
        return False
    args = {"tenant": tenant_id, "authority": authority}
    thread = await session.scalar(text("""
        SELECT t.thread_id FROM agent_threads t JOIN agent_tenant_retention p USING (tenant_id)
        WHERE t.tenant_id=:tenant AND t.owner_id=:tenant AND t.status='sealed' AND NOT t.legal_hold
          AND (p.archive_authority=:authority OR p.archive_authority IS NULL)
        ORDER BY t.updated_at,t.thread_id LIMIT 1 FOR UPDATE OF t SKIP LOCKED
    """), args)
    if thread is None:
        return False
    scoped = {**args, "thread": thread}
    await session.execute(text("""
        INSERT INTO agent_archive_erasures(tenant_id,object_key,object_version)
        SELECT tenant_id,object_key,object_version FROM agent_archive_manifests
        WHERE tenant_id=:tenant AND thread_id=:thread ON CONFLICT DO NOTHING
    """), scoped)
    await session.execute(text("""
        DELETE FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread AND status='sealed'
    """), scoped)
    return True


@dataclass(frozen=True)
class ErasureResult:
    status: str
    next_check: datetime


class VersionEraser(Protocol):
    authority: str

    async def erase(self, key: str, version: str) -> ErasureResult: ...


class S3VersionEraser:
    def __init__(self, client: Any, bucket: str, bucket_owner: str) -> None:
        self.client = client
        self.authority = "s3://" + bucket
        self.bucket = bucket
        self.bucket_owner = bucket_owner

    async def erase(self, key: str, version: str) -> ErasureResult:
        return await asyncio.to_thread(self._erase, key, version)

    def _erase(self, key: str, version: str) -> ErasureResult:
        now = datetime.now(UTC)
        bucket = {"Bucket": self.bucket, "ExpectedBucketOwner": self.bucket_owner}
        args = {**bucket, "Key": key, "VersionId": version}
        try:
            info = self.client.head_object(**args)
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in {"404", "NotFound", "NoSuchVersion", "NoSuchKey"}:
                raise
        else:
            if info.get("VersionId") != version:
                raise ValueError("source did not confirm requested version")
            legal = self.client.get_object_legal_hold(**args).get("LegalHold", {}).get("Status")
            if legal != "OFF":
                return ErasureResult("held", now + timedelta(days=1))
            deadline = info.get("ObjectLockRetainUntilDate")
            if isinstance(deadline, datetime) and deadline > now:
                return ErasureResult("retained", deadline + timedelta(seconds=1))
            if info.get("ObjectLockMode") != "COMPLIANCE" or not isinstance(deadline, datetime):
                return ErasureResult("retry", now + timedelta(days=1))
            # VersionId is mandatory. S3 enforces legal hold and retention again atomically during the mutation.
            self.client.delete_object(**args)

        # A lost delete acknowledgement or a HEAD 404 is insufficient proof for removing the outbox entry.
        # Require a positive authorized listing in the bound bucket, checking both versions and delete markers.
        pages = self.client.get_paginator("list_object_versions").paginate(**bucket, Prefix=key)
        for index, page in enumerate(pages):
            if index >= 16:
                return ErasureResult("retry", now + timedelta(hours=1))
            for group in ("Versions", "DeleteMarkers"):
                if any(v["Key"] == key and v["VersionId"] == version for v in page.get(group, [])):
                    return ErasureResult("retry", now + timedelta(minutes=5))
        return ErasureResult("erased", now)


@otel.tracer.start_as_current_span(
    "durable.retention.erase_version", record_exception=False, set_status_on_exception=False,
)
async def erase_one(factory: async_sessionmaker[AsyncSession], store: VersionEraser, tenant_id: UUID) -> str:
    async with factory.begin() as session:
        released = await erase_sealed_thread(session, tenant_id, store.authority)
    async with factory.begin() as session:
        if await tenant_held(session, tenant_id):
            return "held"
        args: dict[str, Any] = {"tenant": tenant_id, "authority": store.authority}
        row = (await session.execute(text("""
            SELECT q.object_key,q.object_version FROM agent_archive_erasures q
            JOIN agent_tenant_retention p USING (tenant_id)
            LEFT JOIN agent_archive_erasure_receipts r ON r.tenant_id=q.tenant_id
              AND r.key_digest=sha256(convert_to(q.object_key,'UTF8'))
              AND r.version_digest=sha256(convert_to(q.object_version,'UTF8'))
            WHERE q.tenant_id=:tenant AND p.archive_authority=:authority AND NOT p.legal_hold
              AND (r.status IS NULL OR r.next_attempt_at<=clock_timestamp())
              AND NOT EXISTS (SELECT 1 FROM agent_threads t WHERE t.tenant_id=q.tenant_id AND t.legal_hold
                  AND encode(sha256(convert_to(t.thread_id,'UTF8')),'hex')=split_part(q.object_key,'/',3))
              AND NOT EXISTS (SELECT 1 FROM agent_archive_manifests m WHERE m.tenant_id=q.tenant_id
                  AND m.object_key=q.object_key AND m.object_version=q.object_version)
            ORDER BY q.created_at LIMIT 1 FOR UPDATE OF q SKIP LOCKED
        """), args)).first()
        if row is None:
            return "released" if released else "idle"
        key, version = row
        pattern = rf"durable-archive/{tenant_id}/[0-9a-f]{{64}}/[1-9][0-9]*-[1-9][0-9]*-[0-9a-f]{{64}}"
        if not re.fullmatch(pattern, key) or not version or version == "null":
            raise ValueError("invalid tenant archive version reference")
        try:
            outcome = await store.erase(key, version)
        except (ClientError, BotoCoreError, OSError):
            outcome = ErasureResult("retry", datetime.now(UTC) + timedelta(minutes=10))
        await session.execute(text("""
            INSERT INTO agent_archive_erasure_receipts (tenant_id,key_digest,version_digest,status,next_attempt_at)
            VALUES (:tenant,:key_hash,:version_hash,:status,:next)
            ON CONFLICT (tenant_id,key_digest,version_digest) DO UPDATE SET status=excluded.status,
              checked_at=clock_timestamp(),next_attempt_at=excluded.next_attempt_at
        """), {**args, "key_hash": hashlib.sha256(key.encode()).digest(),
               "version_hash": hashlib.sha256(version.encode()).digest(), "status": outcome.status,
               "next": outcome.next_check})
        if outcome.status == "erased":
            await session.execute(text("""
                DELETE FROM agent_archive_erasures
                WHERE tenant_id=:tenant AND object_key=:key AND object_version=:version
            """), {**args, "key": key, "version": version})
    otel.erase_count.add(1, {"outcome": outcome.status})
    return outcome.status


async def main() -> None:
    import boto3
    from botocore.config import Config

    from app.infrastructure.persistence.session import AsyncSessionLocal

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True, type=UUID)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--bucket-owner", required=True)
    args = parser.parse_args()
    client = boto3.client("s3", config=Config(connect_timeout=2, read_timeout=4, retries={"total_max_attempts": 1}))
    status = await erase_one(AsyncSessionLocal, S3VersionEraser(client, args.bucket, args.bucket_owner), args.tenant)
    print(status)


if __name__ == "__main__":
    asyncio.run(main())
