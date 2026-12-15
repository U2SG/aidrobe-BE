"""Fetch one authorized, immutable archive part with no database checkout during object I/O."""

import asyncio
import hashlib
import os
import re
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.durable.control import Refusal
from app.infrastructure.durable import ledger_telemetry as otel
from app.infrastructure.durable.archive import Manifest, read_archive, restore_entry
from app.infrastructure.durable.ledger import ExpiredCursor, LedgerEvent, LedgerIntegrityError, set_tenant


class ArchiveVersionReader:
    def __init__(self, authority: str) -> None:
        match = re.fullmatch(r"s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])", authority)
        if not match:
            raise ValueError("invalid archive authority")
        self.bucket = match[1]
        self.owner = os.getenv("DURABLE_ARCHIVE_BUCKET_OWNER")
        if self.owner is not None and not re.fullmatch(r"[0-9]{12}", self.owner):
            raise ValueError("invalid expected archive account")

    async def read_locked(self, key: str, version: str) -> bytes:
        def get() -> bytes:
            # Construction may resolve instance-role credentials. Do that off the event loop as well.
            config = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})
            client = boto3.client("s3", config=config)
            args = {"Bucket": self.bucket, "Key": key, "VersionId": version}
            if self.owner:
                args["ExpectedBucketOwner"] = self.owner
            try:
                obj = client.get_object(**args)
                stream = obj["Body"]
                try:
                    if obj.get("VersionId") != version or obj.get("ObjectLockMode") != "COMPLIANCE":
                        raise LedgerIntegrityError("immutable archive version unavailable")
                    data: bytes = stream.read(8 * 1024 * 1024 + 1)
                    return data
                finally:
                    stream.close()
            finally:
                client.close()
        return await asyncio.to_thread(get)


async def _locate(
    factory: async_sessionmaker[AsyncSession], tenant: UUID, thread: str, seq: int,
    thread_generation: UUID | None = None,
) -> tuple[Manifest, str, int]:
    args = {"tenant": tenant, "thread": thread, "seq": seq}
    async with factory() as session:
        await set_tenant(session, tenant)
        row = (await session.execute(text("""
            SELECT p.archive_authority,t.archived_through_seq,t.latest_seq_id,t.thread_generation,
                   m.first_seq,m.last_seq,
                   m.object_key,m.object_version,m.archive_sha256
            FROM agent_threads t JOIN users u ON u.id=t.owner_id
            LEFT JOIN agent_tenant_retention p ON p.tenant_id=t.tenant_id
            LEFT JOIN agent_archive_manifests m ON (m.tenant_id,m.thread_id)=(t.tenant_id,t.thread_id)
                AND :seq BETWEEN m.first_seq AND m.last_seq
            WHERE t.tenant_id=:tenant AND t.owner_id=:tenant AND t.product_code='aidrobe' AND t.thread_id=:thread
                AND t.status='active' AND u.deactivated_at IS NULL AND u.purged_at IS NULL
        """), args)).mappings().one_or_none()
    if row is None:
        raise Refusal(404, "thread_unavailable", "Thread unavailable")
    if thread_generation is not None and row["thread_generation"] != thread_generation:
        raise ExpiredCursor("thread_replaced")
    if (row["first_seq"] is None or not row["archive_authority"] or seq > row["archived_through_seq"]
            or seq > row["latest_seq_id"]):
        raise Refusal(503, "archive_unavailable", "Archive extent unavailable")
    manifest = Manifest(tenant, thread, row["first_seq"], row["last_seq"], row["object_key"], row["object_version"],
                        row["archive_sha256"], row["thread_generation"])
    # The database manifest establishes provenance, and this derivation prevents a misplaced manifest
    # from requesting another tenant's object.
    prefix = f"durable-archive/{tenant}/{hashlib.sha256(thread.encode()).hexdigest()}"
    if (manifest.object_key != f"{prefix}/{manifest.first_seq}-{manifest.last_seq}-{manifest.archive_sha256.hex()}"
            or manifest.object_version in {"", "null"}):
        raise Refusal(503, "archive_unavailable", "Invalid archive reference")
    return manifest, str(row["archive_authority"]), int(row["archived_through_seq"])


@otel.tracer.start_as_current_span(
    "durable.recovery.archive_page", record_exception=False, set_status_on_exception=False,
)
async def read_archived_page(
    factory: async_sessionmaker[AsyncSession], tenant_id: UUID, thread_id: str, after_seq: int, through_seq: int,
    limit: int, *, thread_generation: UUID | None = None,
) -> list[LedgerEvent]:
    if not 0 <= after_seq <= through_seq < (1 << 63) or not 1 <= limit <= 1024:
        raise Refusal(422, "invalid_range", "Invalid replay range")
    if after_seq == through_seq:
        return []
    manifest, authority, floor = await _locate(factory, tenant_id, thread_id, after_seq + 1, thread_generation)
    end = min(manifest.last_seq, floor, through_seq, after_seq + limit)
    try:
        entries = await read_archive(ArchiveVersionReader(authority), manifest)
        page = [restore_entry(thread_id, entry) for entry in entries if after_seq < entry["seq_id"] <= end]
    except (BotoCoreError, ClientError, LedgerIntegrityError, ValueError, KeyError, TypeError, OSError) as exc:
        raise Refusal(503, "archive_unavailable", "Verified archive unavailable") from exc
    current, current_authority, _ = await _locate(factory, tenant_id, thread_id, after_seq + 1,
                                                  manifest.thread_generation)
    if current != manifest or current_authority != authority or len(page) != end - after_seq:
        raise Refusal(503, "archive_unavailable", "Archive changed during replay")
    return page
