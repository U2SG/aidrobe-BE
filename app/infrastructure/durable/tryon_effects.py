"""Effect journal for already admitted product jobs, including jobs with no AG-UI Run."""

import asyncio
import hashlib
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.ports.static_tryon import StaticTryOnRequest, StaticTryOnResult
from app.application.ports.tryon_provider import TryOnProviderPort, TryOnReceipt, TryOnState, request_digest
from app.infrastructure.persistence.models.async_job import AsyncJob
from app.infrastructure.persistence.models.outfit_visual import OutfitVisualAsset


class StaleTryOnClaim(Exception):
    pass


class TryOnManualReview(Exception):
    pass


class TryOnCancelled(Exception):
    pass


class TryOnProviderFailed(Exception):
    pass


async def lock_tryon_claim(session: AsyncSession, claim: AsyncJob) -> AsyncJob:
    job = await session.scalar(select(AsyncJob).where(
        AsyncJob.id == claim.id, AsyncJob.job_type == "tryon", AsyncJob.status == "running",
        AsyncJob.user_id == claim.user_id, AsyncJob.target_id == claim.target_id,
        AsyncJob.attempts == claim.attempts, AsyncJob.lease_expires_at == claim.lease_expires_at,
        AsyncJob.lease_expires_at > datetime.now(UTC),
    ).with_for_update())
    if job is None:
        raise StaleTryOnClaim
    return job


class TryOnEffect:
    def __init__(
        self, factory: async_sessionmaker[AsyncSession], job: AsyncJob, ordinal: int,
        provider: TryOnProviderPort, request: StaticTryOnRequest,
    ) -> None:
        self.factory = factory
        self.job = job
        self.provider = provider
        self.request = request
        payload = job.payload or {}
        # A user revive can buy a fresh attempt for an explicitly failed provider operation.
        # A completed operation with a transient download/quality/storage error reuses its receipt.
        generation = payload.get("provider_generation", 0)
        self.slot = f"{generation}/{ordinal}"
        for slot, effect in payload.get("provider_effects", {}).items():
            if slot.endswith(f"/{ordinal}") and effect["status"] == "ready":
                self.slot = slot
                break
        self.key = hashlib.sha256(
            f"{job.user_id}:aidrobe:static_tryon:{job.id}:{self.slot}".encode()
        ).hexdigest()
        self.digest = request_digest(request, provider.pipeline_identity)

    async def _journal(
        self, *, status: str | None = None, request_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        async with self.factory.begin() as session:
            job = await lock_tryon_claim(session, self.job)
            payload = dict(job.payload or {})
            effects = dict(payload.get("provider_effects", {}))
            row = dict(effects.get(self.slot, {}))
            prior = dict(row)
            asset_exists = await session.scalar(select(OutfitVisualAsset.id).where(
                OutfitVisualAsset.id == job.target_id, OutfitVisualAsset.user_id == job.user_id,
                OutfitVisualAsset.visual_type == "static_tryon",
            ))
            cancel = bool(payload.get("provider_cancel_requested")) or asset_exists is None
            if row and (row["key"] != self.key or row["arguments_sha256"] != self.digest):
                status = "manual_review"
            if row.get("status") == "manual_review":
                raise TryOnManualReview
            if not row:
                row = {"key": self.key, "arguments_sha256": self.digest,
                       "pipeline": self.provider.pipeline_identity.as_slug()}
                status = "cancelled" if cancel else "in_flight"
            if status is not None:
                row.update(status=status, claimed_attempt=job.attempts,
                           updated_at=datetime.now(UTC).isoformat())
                if request_id is not None:
                    row["request_id"] = request_id
                effects[self.slot] = row
                job.payload = {**payload, "provider_effects": effects}
        if status == "manual_review":
            raise TryOnManualReview
        # Only the first reservation receives permission for an initial dispatch.
        if not prior and status == "in_flight":
            return {**row, "initial": True}, cancel
        return row, cancel

    async def _query(self, request_id: str | None) -> TryOnReceipt:
        try:
            async with asyncio.timeout(10):
                return await self.provider.query(self.key, request_id)
        except Exception:
            return TryOnReceipt(TryOnState.UNKNOWN)

    async def _cancel(self, request_id: str) -> TryOnReceipt:
        try:
            async with asyncio.timeout(10):
                return await self.provider.cancel(self.key, request_id)
        except Exception:
            return await self._query(request_id)

    async def run(self) -> StaticTryOnResult:
        row, cancel = await self._journal()
        if row["status"] == "cancelled":
            raise TryOnCancelled
        if row["status"] == "failed":
            raise TryOnProviderFailed
        if row["status"] == "ready":
            # A confirmed completion is immutable. A download failure can retry only the read.
            receipt = TryOnReceipt(TryOnState.READY, row.get("request_id"))
        elif row.get("initial"):
            receipt = TryOnReceipt(TryOnState.ABSENT)
        else:
            receipt = await self._query(row.get("request_id"))
        if receipt.state == TryOnState.ABSENT:
            if cancel:
                await self._journal(status="cancelled")
                raise TryOnCancelled
            if not row.get("initial") and (not self.provider.idempotent_submit or row.get("request_id")):
                await self._journal(status="manual_review")
                raise TryOnManualReview
            try:
                async with asyncio.timeout(30):
                    receipt = await self.provider.submit(self.key, self.request)
            except Exception:
                receipt = await self._query(None)
                if receipt.state == TryOnState.ABSENT and self.provider.idempotent_submit:
                    await self._journal(status="absent")
                    raise RuntimeError("tryon_submit_unavailable") from None

        deadline = asyncio.get_running_loop().time() + 90
        while True:
            request_id = receipt.request_id
            expected_id = row.get("request_id")
            if (receipt.state in {TryOnState.ABSENT, TryOnState.UNKNOWN}
                    or not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,192}", request_id)
                    or (expected_id and expected_id != request_id)):
                await self._journal(status="manual_review")
                raise TryOnManualReview
            row, cancel = await self._journal(status=receipt.state.value, request_id=request_id)
            if receipt.state == TryOnState.FAILED:
                raise TryOnProviderFailed
            if receipt.state == TryOnState.CANCELLED:
                raise TryOnCancelled
            if receipt.state == TryOnState.READY:
                if cancel:
                    # Work completed before cancellation. Preserve the known provider outcome.
                    raise TryOnCancelled
                async with asyncio.timeout(30):
                    result = await self.provider.read_result(self.key, request_id, self.request)
                if result.identity != self.provider.pipeline_identity:
                    await self._journal(status="manual_review")
                    raise TryOnManualReview
                return result
            if asyncio.get_running_loop().time() >= deadline:
                if self.job.attempts >= self.job.max_attempts:
                    await self._journal(status="manual_review")
                raise TimeoutError("tryon_pending")
            if cancel:
                # Persist intent before a single cancellation attempt. A lost response is queried.
                async with self.factory.begin() as session:
                    job = await lock_tryon_claim(session, self.job)
                    payload = dict(job.payload or {})
                    was_sent = payload.get("provider_cancel_sent", [])
                    if self.key not in was_sent:
                        job.payload = {**payload, "provider_cancel_sent": [*was_sent, self.key]}
                if self.key not in was_sent:
                    receipt = await self._cancel(request_id)
                    continue
            await asyncio.sleep(1)
            receipt = await self._query(request_id)


async def reconcile_stopped_tryon(
    factory: async_sessionmaker[AsyncSession], *, job_id: UUID, owner_id: UUID,
    provider: TryOnProviderPort | None, receipt_hint: str | None = None,
) -> int:
    """Query unresolved operations after the final lease expires. A callback can only narrow this query."""
    async with factory() as session:
        job = await session.scalar(select(AsyncJob).where(
            AsyncJob.id == job_id, AsyncJob.user_id == owner_id,
            AsyncJob.job_type == "tryon", AsyncJob.status == "dead",
        ))
        if job is None:
            return 0
        effects = dict((job.payload or {}).get("provider_effects", {}))

    changed = 0
    for slot, prior in effects.items():
        if prior["status"] not in {"pending", "in_flight"}:
            continue
        request_id = prior.get("request_id")
        if receipt_hint is not None and receipt_hint != request_id:
            continue
        receipt = TryOnReceipt(TryOnState.UNKNOWN)
        if provider is not None and prior["pipeline"] == provider.pipeline_identity.as_slug():
            try:
                async with asyncio.timeout(10):
                    receipt = await provider.query(prior["key"], request_id)
            except Exception:
                pass
        state = "manual_review"
        if (receipt.state in {TryOnState.READY, TryOnState.CANCELLED, TryOnState.FAILED}
                and receipt.request_id and re.fullmatch(r"[A-Za-z0-9._:-]{1,192}", receipt.request_id)
                and (request_id is None or receipt.request_id == request_id)):
            state = receipt.state.value
        if (receipt.state == TryOnState.ABSENT and not request_id
                and provider is not None and provider.idempotent_submit):
            state = "absent"
        async with factory.begin() as session:
            job = await session.scalar(select(AsyncJob).where(
                AsyncJob.id == job_id, AsyncJob.user_id == owner_id,
                AsyncJob.job_type == "tryon", AsyncJob.status == "dead",
            ).with_for_update())
            if job is None:
                continue
            payload = dict(job.payload or {})
            current = dict(payload.get("provider_effects", {}))
            if current.get(slot) != prior:
                continue
            row = {**prior, "status": state, "updated_at": datetime.now(UTC).isoformat()}
            if state in {"ready", "failed", "cancelled"}:
                row["request_id"] = receipt.request_id
            current[slot] = row
            job.payload = {**payload, "provider_effects": current}
            if state == "manual_review":
                job.last_error = state
            changed += 1
    return changed
