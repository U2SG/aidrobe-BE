from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.infrastructure.durable.archive_erasures import S3VersionEraser, erase_one


class S3Double:
    def __init__(self) -> None:
        self.hold = "ON"
        self.deadline = datetime.now(UTC) + timedelta(days=1)
        self.deleted: list[dict[str, Any]] = []

    def head_object(self, **args: Any) -> dict[str, Any]:
        return {"VersionId": args["VersionId"], "ObjectLockRetainUntilDate": self.deadline,
                "ObjectLockMode": "COMPLIANCE"}

    def get_object_legal_hold(self, **args: Any) -> dict[str, Any]:
        return {"LegalHold": {"Status": self.hold}}

    def delete_object(self, **args: Any) -> None:
        self.deleted.append(args)

    def get_paginator(self, command: str) -> "S3Double":
        assert command == "list_object_versions"
        return self

    def paginate(self, **args: Any) -> list[dict[str, Any]]:
        assert args["ExpectedBucketOwner"] == "test"
        return [{"Versions": [{"Key": args["Prefix"], "VersionId": "other-version"}]}]


async def test_exact_version_and_retention_guards(postgres_url: str) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant = uuid4()
    key = f"durable-archive/{tenant}/{'a' * 64}/1-1-{'b' * 64}"
    s3 = S3Double()
    eraser = S3VersionEraser(s3, "test-archive", "test")
    try:
        async with factory.begin() as db:
            await db.execute(text("""
                INSERT INTO agent_tenant_retention(tenant_id,legal_hold,archive_authority) VALUES (:t,true,:authority)
            """), {"t": tenant, "authority": eraser.authority})
            await db.execute(text("""
                INSERT INTO agent_archive_erasures(tenant_id,object_key,object_version) VALUES (:t,:k,'exact')
            """), {"t": tenant, "k": key})
        assert await erase_one(factory, eraser, tenant) == "held"
        async with factory.begin() as db:
            await db.execute(text("UPDATE agent_tenant_retention SET legal_hold=false WHERE tenant_id=:t"),
                             {"t": tenant})
        assert await erase_one(factory, S3VersionEraser(s3, "different", "test"), tenant) == "idle"
        assert await erase_one(factory, eraser, tenant) == "held"
        assert not s3.deleted
        s3.hold = "OFF"
        async with factory.begin() as db:
            await db.execute(text("UPDATE agent_archive_erasure_receipts SET next_attempt_at=now() WHERE tenant_id=:t"),
                             {"t": tenant})
        assert await erase_one(factory, eraser, tenant) == "retained"
        assert not s3.deleted
        s3.deadline = datetime.now(UTC) - timedelta(days=1)
        async with factory.begin() as db:
            await db.execute(text("UPDATE agent_archive_erasure_receipts SET next_attempt_at=now() WHERE tenant_id=:t"),
                             {"t": tenant})
        assert await erase_one(factory, eraser, tenant) == "erased"
        assert s3.deleted == [{"Bucket": "test-archive", "ExpectedBucketOwner": "test", "Key": key,
                               "VersionId": "exact"}]
        assert await erase_one(factory, eraser, tenant) == "idle"
    finally:
        await engine.dispose()
