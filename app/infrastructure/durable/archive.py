"""Offline archive/retention operations. Only immutable, version-addressed objects qualify for pruning."""

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from botocore.exceptions import ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.durable.protocol import validate_event
from app.infrastructure.durable import ledger_telemetry as otel
from app.infrastructure.durable.archive_erasures import tenant_held
from app.infrastructure.durable.ledger import LedgerEvent, LedgerIntegrityError, canonical_bytes, set_tenant
from app.infrastructure.durable.ledger_projection import verify_archive_replay

_MAX_ROWS = 64
_MAX_OBJECT_BYTES = 8 * 1024 * 1024


class ArchiveReader(Protocol):
    async def read_locked(self, key: str, version: str) -> bytes: ...


class ArchiveStore(ArchiveReader, Protocol):
    authority: str

    async def put_locked(self, key: str, data: bytes) -> str: ...


class S3ArchiveStore:
    """Use a private versioned archive bucket configured with S3 Object Lock."""

    def __init__(self, client: Any, bucket: str, retain_until: datetime, *, bucket_owner: str | None = None) -> None:
        self.authority = "s3://" + bucket
        self.client = client
        self.bucket = bucket
        self.retain_until = retain_until
        self.owner_args = {"ExpectedBucketOwner": bucket_owner} if bucket_owner is not None else {}

    async def put_locked(self, key: str, data: bytes) -> str:
        if self.retain_until <= datetime.now(UTC) + timedelta(days=1):
            raise ValueError("archive retention deadline is too close")
        try:
            result = await asyncio.to_thread(
                self.client.put_object, Bucket=self.bucket, Key=key, Body=data, ContentType="application/json",
                IfNoneMatch="*", ObjectLockMode="COMPLIANCE", ObjectLockLegalHoldStatus="OFF",
                ObjectLockRetainUntilDate=self.retain_until, ChecksumAlgorithm="SHA256", **self.owner_args,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in {"412", "PreconditionFailed"}:
                raise
            # Lost upload acknowledgment. Reuse the immutable content-addressed version after full readback.
            result = await asyncio.to_thread(self.client.head_object, Bucket=self.bucket, Key=key, **self.owner_args)
        version = result.get("VersionId")
        if not isinstance(version, str) or version in {"", "null"}:
            raise LedgerIntegrityError("archive has no immutable version")
        return version

    async def read_locked(self, key: str, version: str) -> bytes:
        def read() -> bytes:
            obj = self.client.get_object(Bucket=self.bucket, Key=key, VersionId=version, **self.owner_args)
            body = obj["Body"]
            try:
                deadline = obj.get("ObjectLockRetainUntilDate")
                if (not isinstance(deadline, datetime) or deadline <= datetime.now(UTC) + timedelta(days=1)
                        or obj.get("ObjectLockMode") != "COMPLIANCE" or obj.get("VersionId") != version):
                    raise LedgerIntegrityError("object lock or version is unavailable")
                data: bytes = body.read(_MAX_OBJECT_BYTES + 1)
                if len(data) > _MAX_OBJECT_BYTES:
                    raise LedgerIntegrityError("archive exceeds size bound")
                return data
            finally:
                body.close()
        return await asyncio.to_thread(read)


@dataclass(frozen=True)
class Manifest:
    tenant_id: UUID
    thread_id: str
    first_seq: int
    last_seq: int
    object_key: str
    object_version: str
    archive_sha256: bytes
    thread_generation: UUID


def restore_entry(thread_id: str, entry: dict[str, Any]) -> LedgerEvent:
    return LedgerEvent(thread_id=thread_id, seq_id=int(entry["seq_id"]), run_id=entry["run_id"],
                       payload=entry["payload"], created_at=datetime.fromisoformat(entry["created_at"]),
                       domain_commit_id=UUID(entry["domain_commit_id"]) if entry["domain_commit_id"] else None,
                       payload_sha256=bytes.fromhex(entry["digest"]))


async def read_archive(store: ArchiveReader, manifest: Manifest) -> list[dict[str, Any]]:
    body = await store.read_locked(manifest.object_key, manifest.object_version)
    if len(body) > _MAX_OBJECT_BYTES or hashlib.sha256(body).digest() != manifest.archive_sha256:
        raise LedgerIntegrityError("archive digest mismatch")
    decoded = json.loads(body)
    events: list[dict[str, Any]] = decoded["events"]
    if (decoded["version"] != 1 or decoded["tenant_id"] != str(manifest.tenant_id)
            or decoded["thread_generation"] != str(manifest.thread_generation)
            or decoded["thread_id"] != manifest.thread_id or len(events) != manifest.last_seq - manifest.first_seq + 1):
        raise LedgerIntegrityError("archive identity or extent mismatch")
    for seq, entry in enumerate(events, manifest.first_seq):
        event = validate_event(entry["payload"])
        if (entry["seq_id"] != seq or event["type"] != entry["event_type"]
                or entry["protocol_version"] != "1.0" or event.get("threadId", manifest.thread_id) != manifest.thread_id
                or event.get("runId", entry["run_id"]) != entry["run_id"]
                or event.get("subagentRunId") != entry["subagent_run_id"]
                or hashlib.sha256(canonical_bytes(event)).hexdigest() != entry["digest"]):
            raise LedgerIntegrityError("archive event mismatch")
    return events


@otel.tracer.start_as_current_span("durable.retention.archive", record_exception=False, set_status_on_exception=False)
async def archive_prefix(
    factory: async_sessionmaker[AsyncSession], store: ArchiveStore, tenant_id: UUID, thread_id: str,
    retention: timedelta, *, thread_generation: UUID | None = None, existing_only: bool = False,
) -> Manifest | None:
    if retention <= timedelta(0):
        raise ValueError("retention must be positive")
    args = {"tenant": tenant_id, "thread": thread_id, "retention": retention, "limit": _MAX_ROWS}
    async with factory() as session:
        await set_tenant(session, tenant_id)
        thread = (await session.execute(text("""
            SELECT archived_through_seq,thread_generation FROM agent_threads
            WHERE tenant_id=:tenant AND thread_id=:thread AND status='active' AND NOT legal_hold FOR SHARE
        """), args)).one_or_none()
        if thread is None or (thread_generation is not None and thread.thread_generation != thread_generation):
            return None
        first = int(thread.archived_through_seq) + 1
        existing = (await session.execute(text("""
            SELECT tenant_id,thread_id,first_seq,last_seq,object_key,object_version,archive_sha256
            FROM agent_archive_manifests WHERE tenant_id=:tenant AND thread_id=:thread AND :first BETWEEN first_seq
            AND last_seq
        """), {**args, "first": first})).mappings().first()
        if existing is not None:
            return Manifest(tenant_id, thread_id, existing["first_seq"], existing["last_seq"], existing["object_key"],
                            existing["object_version"], existing["archive_sha256"], thread.thread_generation)
        if existing_only:
            return None
        rows = (await session.execute(text("""
            SELECT e.seq_id,e.run_id,e.subagent_run_id,e.event_type,e.protocol_version,e.domain_commit_id,
                   e.payload,encode(e.payload_sha256,'hex') AS digest,e.classification,e.created_at,
                   coalesce((SELECT jsonb_agg(jsonb_build_object('aggregate_type',r.aggregate_type,
                       'aggregate_id',r.aggregate_id,'revision',r.revision,'product_code',r.product_code)
                       ORDER BY r.aggregate_type,r.aggregate_id) FROM agent_event_domain_refs r
                       WHERE (r.tenant_id,r.thread_id,r.seq_id)=(e.tenant_id,e.thread_id,e.seq_id)), '[]') AS refs
            FROM agent_event_log e WHERE e.tenant_id=:tenant AND e.thread_id=:thread AND e.seq_id>=:first
              AND e.created_at <= clock_timestamp() - CAST(:retention AS interval)
            ORDER BY e.seq_id LIMIT :limit
        """), {**args, "first": first})).mappings().all()
    entries: list[dict[str, Any]] = []
    size = 0
    for row in rows:
        if row["seq_id"] != first + len(entries):
            break
        entry = {**row, "created_at": row["created_at"].astimezone(UTC).isoformat(),
                 "domain_commit_id": str(row["domain_commit_id"]) if row["domain_commit_id"] else None}
        size += len(canonical_bytes(entry)) + 1
        if size > _MAX_OBJECT_BYTES - 8192:
            break
        entries.append(entry)
    if not entries:
        return None
    generation = thread.thread_generation
    body = canonical_bytes({"version": 1, "tenant_id": str(tenant_id), "thread_id": thread_id,
                            "thread_generation": str(generation), "events": entries})
    digest = hashlib.sha256(body).digest()
    last = entries[-1]["seq_id"]
    key = f"durable-archive/{tenant_id}/{hashlib.sha256(thread_id.encode()).hexdigest()}/{first}-{last}-{digest.hex()}"
    async with factory.begin() as session:
        await set_tenant(session, tenant_id)
        bound = await session.scalar(text("""
            INSERT INTO agent_tenant_retention (tenant_id,archive_authority) VALUES (:tenant,:authority)
            ON CONFLICT (tenant_id) DO UPDATE SET archive_authority=excluded.archive_authority
            WHERE NOT agent_tenant_retention.legal_hold AND (agent_tenant_retention.archive_authority IS NULL
                OR agent_tenant_retention.archive_authority=excluded.archive_authority)
            RETURNING archive_authority
        """), {**args, "authority": store.authority})
        if bound is None:
            return None
    version = await store.put_locked(key, body)
    manifest = Manifest(tenant_id, thread_id, first, last, key, version, digest, generation)
    await read_archive(store, manifest)
    async with factory.begin() as session:
        await tenant_held(session, tenant_id)
        current = await session.scalar(text("""
            SELECT thread_generation FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread
              AND status='active' FOR SHARE
        """), args)
        upload = {**args, "first": first, "last": last, "key": key, "version": version, "digest": digest}
        if current != generation:
            # Account erasure may complete while S3 is processing the upload.
            # Keep the exact version as a deletion obligation outside Thread cascades.
            await session.execute(text("""
                INSERT INTO agent_archive_erasures (tenant_id,object_key,object_version)
                VALUES (:tenant,:key,:version) ON CONFLICT DO NOTHING
            """), upload)
            return None
        inserted_manifest = (await session.execute(text("""
            INSERT INTO agent_archive_manifests (tenant_id,thread_id,first_seq,last_seq,object_key,
                                                 object_version,archive_sha256)
            VALUES (:tenant,:thread,:first,:last,:key,:version,:digest) ON CONFLICT DO NOTHING RETURNING first_seq
        """), upload)).first()
        if inserted_manifest is None:
            # Concurrent writer won. Its independently verified version is the only one eligible for pruning.
            await session.execute(text("""
                INSERT INTO agent_archive_erasures (tenant_id,object_key,object_version)
                SELECT :tenant,:key,:version WHERE NOT EXISTS (
                    SELECT 1 FROM agent_archive_manifests WHERE tenant_id=:tenant AND thread_id=:thread
                      AND object_key=:key AND object_version=:version
                ) ON CONFLICT DO NOTHING
            """), upload)
            return None
    otel.archive_count.add(len(entries), {"operation": "verified"})
    return manifest


@otel.tracer.start_as_current_span("durable.retention.prune", record_exception=False, set_status_on_exception=False)
async def prune_verified(
    factory: async_sessionmaker[AsyncSession], store: ArchiveStore, manifest: Manifest, *,
    retention: timedelta, pressure_ok: Callable[[], Awaitable[bool | int]], rows_per_second: int = 10,
) -> int:
    """One resumable short DELETE. Fail closed on pressure, missing snapshot, changed source or legal hold."""
    if not 1 <= rows_per_second <= _MAX_ROWS or retention <= timedelta(0):
        raise ValueError("invalid pruning budget")
    records = await read_archive(store, manifest)
    budget = await pressure_ok()
    if budget is False or budget == 0:
        return 0
    if budget is not True:
        if not isinstance(budget, int) or budget < 0:
            raise ValueError("invalid pressure budget")
        rows_per_second = min(rows_per_second, budget)
    approved_at = time.monotonic()
    args: dict[str, Any] = {"tenant": manifest.tenant_id, "thread": manifest.thread_id, "first": manifest.first_seq,
                            "last": manifest.last_seq, "digest": manifest.archive_sha256, "key": manifest.object_key,
                            "version": manifest.object_version, "retention": retention}
    async with factory.begin() as session:
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await session.execute(text("SET LOCAL statement_timeout = '5s'"))
        if await tenant_held(session, manifest.tenant_id):
            return 0
        row = (await session.execute(text("""
            SELECT t.archived_through_seq,d.last_dispatched_seq,s.* FROM agent_threads t
            JOIN agent_thread_dispatch_state d USING (tenant_id,thread_id)
            JOIN agent_archive_manifests m USING (tenant_id,thread_id)
            JOIN agent_tenant_retention p ON p.tenant_id=t.tenant_id AND p.archive_authority=:authority
            JOIN LATERAL (SELECT through_seq_id,projection_version,state_projection,messages_projection,
                                 domain_watermarks,recovery_projection,projection_sha256 FROM agent_thread_snapshots
                          WHERE tenant_id=t.tenant_id AND thread_id=t.thread_id AND recovery_projection IS NOT NULL
                          ORDER BY through_seq_id DESC LIMIT 1) s ON true
            WHERE t.tenant_id=:tenant AND t.thread_id=:thread AND t.thread_generation=:generation
              AND t.status='active' AND NOT t.legal_hold
              AND t.next_prune_at<=clock_timestamp()
              AND m.first_seq=:first AND m.last_seq=:last AND m.archive_sha256=:digest
              AND m.object_key=:key AND m.object_version=:version
              AND t.archived_through_seq BETWEEN m.first_seq-1 AND m.last_seq-1 FOR UPDATE OF t
        """), {**args, "authority": store.authority, "generation": manifest.thread_generation})).mappings().first()
        if row is None:
            return 0
        proof = {key: row[key] for key in ("through_seq_id", "projection_version", "state_projection",
                                           "messages_projection", "domain_watermarks", "recovery_projection")}
        if hashlib.sha256(canonical_bytes(proof)).digest() != row["projection_sha256"]:
            raise LedgerIntegrityError("recovery snapshot checksum mismatch")
        start = int(row["archived_through_seq"]) + 1
        end = min(start + rows_per_second - 1, manifest.last_seq, row["last_dispatched_seq"], row["through_seq_id"])
        if end < start:
            return 0
        expected = {entry["seq_id"]: entry for entry in records if start <= entry["seq_id"] <= end}
        replay = [restore_entry(manifest.thread_id, entry) for entry in expected.values()]
        await verify_archive_replay(session, manifest.tenant_id, manifest.thread_id, start - 1, replay)
        refs = (await session.execute(text("""
            SELECT seq_id,product_code,aggregate_type,aggregate_id,revision FROM agent_event_domain_refs
            WHERE tenant_id=:tenant AND thread_id=:thread AND seq_id BETWEEN :start AND :end
        """), {**args, "start": start, "end": end})).all()
        references = {(seq, ref["product_code"], ref["aggregate_type"], ref["aggregate_id"], ref["revision"])
                      for seq, entry in expected.items() for ref in entry["refs"]}
        if {tuple(row) for row in refs} != references:
            raise LedgerIntegrityError("archive and online domain references differ")
        if time.monotonic() - approved_at > 5:
            raise TimeoutError("retention pressure observation expired before pruning")
        removed = (await session.execute(text("""
            DELETE FROM agent_event_log WHERE tenant_id=:tenant AND thread_id=:thread AND seq_id BETWEEN :start AND :end
              AND created_at <= clock_timestamp()-CAST(:retention AS interval)
            RETURNING seq_id,encode(payload_sha256,'hex') AS digest,payload,run_id,protocol_version,
                      domain_commit_id,event_type,created_at,classification,subagent_run_id
        """), {**args, "start": start, "end": end})).all()
        if {row.seq_id for row in removed} != set(expected):
            raise LedgerIntegrityError("archive and online source differ")
        for source in removed:
            entry = expected[source.seq_id]
            if (hashlib.sha256(canonical_bytes(source.payload)).hexdigest() != entry["digest"]
                    or source.digest != entry["digest"] or source.run_id != entry["run_id"]
                    or source.event_type != entry["event_type"] or source.subagent_run_id != entry["subagent_run_id"]
                    or source.protocol_version != entry["protocol_version"]
                    or source.classification != entry["classification"]
                    or (str(source.domain_commit_id) if source.domain_commit_id else None) != entry["domain_commit_id"]
                    or source.created_at.astimezone(UTC).isoformat() != entry["created_at"]):
                raise LedgerIntegrityError("archive and online source differ")
        await session.execute(text("""
            UPDATE agent_threads SET archived_through_seq=:end, next_prune_at=clock_timestamp()+interval '1 second'
            WHERE tenant_id=:tenant AND thread_id=:thread
        """), {**args, "end": end})
    otel.archive_count.add(len(removed), {"operation": "pruned"})
    return len(removed)
