"""Prepare or prune one verified archive prefix for one explicit Thread generation."""

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.durable.archive import ArchiveStore, S3ArchiveStore, archive_prefix, prune_verified
from app.infrastructure.durable.archive_erasures import tenant_held
from app.infrastructure.durable.ledger import LedgerIntegrityError, SnapshotUnavailable, materialize_snapshot
from app.infrastructure.durable.retention_pressure import Policy, measure_pressure, read_bounded


async def prepare_one(
    factory: async_sessionmaker[AsyncSession], store: ArchiveStore, tenant: UUID, thread: str, generation: UUID,
    retention: timedelta,
) -> dict[str, Any]:
    async with factory.begin() as db:
        if await tenant_held(db, tenant):
            return {"status": "held"}
        selected = await db.scalar(text("""
            SELECT thread_generation FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread
              AND thread_generation=:generation AND status='active' AND NOT legal_hold FOR SHARE
        """), {"tenant": tenant, "thread": thread, "generation": generation})
        if selected is None:
            return {"status": "thread_unavailable"}
        snapshot = await materialize_snapshot(db, tenant, thread)
    manifest = await archive_prefix(factory, store, tenant, thread, retention, thread_generation=generation)
    if manifest is None:
        return {"status": "no_prefix"}
    return {"status": "manifest_available", "first_seq": str(manifest.first_seq), "last_seq": str(manifest.last_seq),
            "snapshot_through": str(snapshot["through_seq_id"])}


async def prune_one(
    factory: async_sessionmaker[AsyncSession], store: ArchiveStore, tenant: UUID, thread: str, generation: UUID,
    retention: timedelta, rows_per_second: int, policy: Policy, storage_sample: Path,
) -> dict[str, Any]:
    manifest = await archive_prefix(factory, store, tenant, thread, retention, thread_generation=generation,
                                    existing_only=True)
    if manifest is None:
        return {"status": "no_verified_prefix", "removed": 0}
    pressure: dict[str, Any] = {}

    async def within_limits() -> int:
        pressure.update(await measure_pressure(factory, tenant, thread, generation, policy, storage_sample))
        budget = max(1, int(rows_per_second * pressure["available_fraction"])) if pressure["allowed"] else 0
        pressure["batch_row_budget"] = budget
        return budget

    removed = await prune_verified(factory, store, manifest, retention=retention, pressure_ok=within_limits,
                                   rows_per_second=rows_per_second)
    return {"status": "pruned" if removed else "paused" if not pressure["allowed"] else "not_ready",
            "removed": removed, "pressure": pressure}


async def main() -> None:
    from app.infrastructure.persistence.session import AsyncSessionLocal

    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    prepare = modes.add_parser("archive", help="Create a resync base and verify one immutable S3 prefix")
    prune = modes.add_parser("prune", help="Prune one pressure-checked batch under an existing manifest")
    for sub in (prepare, prune):
        sub.add_argument("--tenant", required=True, type=UUID)
        sub.add_argument("--thread", required=True)
        sub.add_argument("--generation", required=True, type=UUID)
        sub.add_argument("--bucket", required=True)
        sub.add_argument("--bucket-owner", required=True)
        sub.add_argument("--online-retention-days", required=True, type=int)
    prepare.add_argument("--object-retain-until", required=True, type=datetime.fromisoformat)
    prune.add_argument("--rows-per-second", required=True, type=int, choices=range(1, 65))
    prune.add_argument("--policy", required=True, type=Path)
    prune.add_argument("--storage-sample", required=True, type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]{12}", args.bucket_owner) or not 1 <= args.online_retention_days <= 36500:
        parser.error("expected a 12-digit bucket owner and a positive retention of at most 36500 days")
    deadline = args.object_retain_until if args.action == "archive" else datetime.now(UTC)
    if deadline.tzinfo is None:
        parser.error("object retention must include its timezone")
    retention = timedelta(days=args.online_retention_days)
    config = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})
    try:
        policy = Policy.model_validate_json(read_bounded(args.policy)) if args.action == "prune" else None
        client = await asyncio.to_thread(boto3.client, "s3", config=config)
        try:
            store = S3ArchiveStore(client, args.bucket, deadline, bucket_owner=args.bucket_owner)
            if policy is None:
                report = await prepare_one(AsyncSessionLocal, store, args.tenant, args.thread, args.generation,
                                           retention)
            else:
                report = await prune_one(AsyncSessionLocal, store, args.tenant, args.thread, args.generation,
                                         retention, args.rows_per_second, policy, args.storage_sample)
        finally:
            client.close()
    except (SQLAlchemyError, BotoCoreError, ClientError, OSError, ValueError,
            LedgerIntegrityError, SnapshotUnavailable) as exc:
        print(json.dumps({"status": "unavailable", "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    asyncio.run(main())
