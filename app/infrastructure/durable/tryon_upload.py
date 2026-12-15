"""Publish quality-approved renders with independent object keys and durable cleanup on lost acknowledgement."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports.storage import ObjectStoragePort
from app.infrastructure.durable.tryon_effects import StaleTryOnClaim, TryOnCancelled, lock_tryon_claim
from app.infrastructure.persistence.models.async_job import AsyncJob
from app.infrastructure.persistence.models.outfit_visual import OutfitVisualAsset
from app.infrastructure.storage.object_key import static_preview_object_key
from app.infrastructure.workers.job_runtime import enqueue, mark_failed, mark_succeeded


async def publish_tryon_result(
    factory: async_sessionmaker[AsyncSession], claim: AsyncJob, *, user_id: UUID, asset_id: UUID,
    image: bytes, quality_signals: dict[str, object], storage: ObjectStoragePort,
) -> bool:
    async with factory.begin() as session:
        job = await lock_tryon_claim(session, claim)
        payload = job.payload or {}
        if payload.get("provider_cancel_requested"):
            raise TryOnCancelled
        asset = await session.scalar(select(OutfitVisualAsset.id).where(
            OutfitVisualAsset.id == asset_id, OutfitVisualAsset.user_id == user_id,
        ))
        if asset is None:
            await mark_failed(session, job.id, claimed_attempt=claim.attempts, error="asset_not_found")
            return False
        nonce = uuid4().hex
        canonical = static_preview_object_key(user_id, asset_id)
        # Even two deliveries of the same claim never get the same writable object.
        first = not payload.get("upload_started") and job.attempts == 1 and not payload.get("provider_generation")
        key = canonical if first else f"{canonical.removesuffix('.png')}-{nonce}.png"
        cleanup, _ = await enqueue(
            session, job_type="avatar_purge", idempotency_key=f"tryon-upload:{nonce}",
            user_id=user_id, target_id=asset_id, payload={"user_id": str(user_id), "object_keys": [key]},
        )
        assert job.lease_expires_at is not None
        cleanup.next_run_at = job.lease_expires_at + timedelta(minutes=2)
        cleanup_id = cleanup.id
        job.payload = {**payload, "upload_started": True}

    # A write timeout has an ambiguous result. Leave the pre-registered cleanup armed.
    async with asyncio.timeout(30):
        await storage.put_object(key, image, "image/png")

    try:
        async with factory.begin() as session:
            job = await lock_tryon_claim(session, claim)
            if (job.payload or {}).get("provider_cancel_requested"):
                raise TryOnCancelled
            row = await session.scalar(select(OutfitVisualAsset).where(
                OutfitVisualAsset.id == asset_id, OutfitVisualAsset.user_id == user_id,
            ).with_for_update())
            if row is None:
                await mark_failed(session, job.id, claimed_attempt=claim.attempts, error="asset_not_found")
            else:
                cleanup_job = await session.get(AsyncJob, cleanup_id, with_for_update=True)
                if cleanup_job is None or cleanup_job.status != "queued":
                    raise StaleTryOnClaim
                row.generation_status = "ready"
                row.object_key = key
                row.quality_signals = quality_signals
                if not await mark_succeeded(session, job.id, claimed_attempt=claim.attempts):
                    raise StaleTryOnClaim
                cleanup_job.status = "succeeded"
                cleanup_job.result = {"adopted": True}
                return True
    except (StaleTryOnClaim, TryOnCancelled):
        # This invocation owns an unadopted key. A newer upload has a different key.
        # The queued cleanup can retry deletion if this process dies.
        await storage.delete_objects([key])
        raise
    await storage.delete_objects([key])
    return False
