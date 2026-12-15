import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.paid_generation_admission import settle_terminal_reservations
from app.application.ports.static_tryon import StaticTryOnRequest
from app.application.ports.tryon_provider import TryOnReceipt, TryOnState
from app.application.purchase.request_static_preview import PreviewRefusal, PreviewRefused
from app.infrastructure.durable import tryon_activity
from app.infrastructure.durable.tryon_effects import reconcile_stopped_tryon
from app.infrastructure.durable.tryon_workflow import TryOnClaimRef
from app.infrastructure.persistence.models.async_job import AsyncJob
from app.infrastructure.persistence.models.paid_generation import PaidGenerationReservation
from app.infrastructure.vision.fake_static_tryon import FakeStaticTryOn
from app.infrastructure.vision.fake_tryon_provider import FakeTryOnProvider, verify_fake_callback
from app.infrastructure.workers.job_runtime import claim_one, recover_expired_leases
from app.infrastructure.workers.static_tryon_worker import _process_one
from tests.services.test_v3_static_preview_jobs import (
    _asset,
    _FakeStorage,
    _jobs,
    _only_job,
    _request,
    _seed_preview_ready_user,
    _settings,
)
from tests.services.test_v3_static_preview_jobs import (
    factory as factory,
)
from tests.services.test_v3_static_preview_jobs import (
    storage as storage,
)

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "contracts/fixtures/providers/tryon-contract.json").read_text("utf-8")
)["cases"]


def _ref(job: AsyncJob) -> TryOnClaimRef:
    assert job.lease_expires_at is not None
    return TryOnClaimRef(
        str(job.id), str(job.user_id), str(job.target_id), job.attempts, job.lease_expires_at.isoformat(),
    )


@pytest.mark.parametrize("case", CASES)
async def test_reconcile_submit_and_cancel_before_spending_again(
    factory: async_sessionmaker[AsyncSession], storage: _FakeStorage, monkeypatch: pytest.MonkeyPatch,
    case: dict[str, str],
) -> None:
    monkeypatch.setattr(tryon_activity, "AsyncSessionLocal", factory)
    owner = await _seed_preview_ready_user(factory)
    requested = await _request(factory, owner)
    async with factory() as session:
        job = await claim_one(session, ["tryon"])
    assert job is not None

    class ScriptedProvider(FakeTryOnProvider):
        submits = 0
        queries = 0
        cancels = 0

        async def submit(self, key: str, request: StaticTryOnRequest) -> TryOnReceipt:
            self.submits += 1
            if case["submit"] == "pending":
                await tryon_activity.record_tryon_cancellation(_ref(job))
                return TryOnReceipt(TryOnState.PENDING, self._ticket(key))
            raise TimeoutError

        async def query(self, key: str, request_id: str | None) -> TryOnReceipt:
            self.queries += 1
            return TryOnReceipt(TryOnState(case["query"]), self._ticket(key))

        async def cancel(self, key: str, request_id: str) -> TryOnReceipt:
            self.cancels += 1
            return TryOnReceipt(TryOnState.CANCELLED, request_id)

    port = ScriptedProvider(FakeStaticTryOn())
    await _process_one(job, provider=port)
    persisted = await _only_job(factory)
    effect = (persisted.payload or {})["provider_effects"]["0/0"]
    assert effect["status"] == case["effect"] and persisted.status == case["job"]
    assert port.submits == 1 and port.queries == int(case["submit"] == "lost_ack")
    assert port.cancels == int(case["submit"] == "pending")
    assert (await _asset(factory, requested.asset_id)).generation_status == (
        "ready" if case["effect"] == "ready" else "failed"
    )
    if case["effect"] == "manual_review":
        async with factory.begin() as session:
            assert not await settle_terminal_reservations(session, job_type="tryon", job_id=job.id)
            reservation = (await session.scalars(select(PaidGenerationReservation).where(
                PaidGenerationReservation.job_id == job.id,
            ))).one()
            assert reservation.outcome is None
    assert not (await _request(factory, owner)).created
    await _process_one(job, provider=port)
    assert port.submits == 1


async def test_reconcile_crashed_final_attempt_only_accepts_bound_authenticated_receipt(
    factory: async_sessionmaker[AsyncSession], storage: _FakeStorage,
) -> None:
    owner = await _seed_preview_ready_user(factory)
    await _request(factory, owner)
    job = await _only_job(factory)
    provider = FakeTryOnProvider(FakeStaticTryOn())
    key = "synthetic-job-key"
    receipt = provider._ticket(key)
    signed_at = "1700000000"
    callback_key = b"synthetic-contract-fixture"
    body = receipt.encode()
    signature = hmac.new(callback_key, signed_at.encode() + b"." + body, hashlib.sha256).hexdigest()
    hint = verify_fake_callback(body, signed_at=signed_at, signature=signature, secret=callback_key, now=int(signed_at))
    for invalid, timestamp in [(signature, int(signed_at) + 301), ("0" * 64, int(signed_at))]:
        with pytest.raises(ValueError, match="invalid_tryon_callback"):
            verify_fake_callback(body, signed_at=signed_at, signature=invalid, secret=callback_key, now=timestamp)
    async with factory.begin() as session:
        stopped = await session.get(AsyncJob, job.id)
        assert stopped is not None
        stopped.status = "dead"
        stopped.payload = {**(stopped.payload or {}), "provider_effects": {"0/0": {
            "status": "pending", "key": key, "request_id": receipt,
            "pipeline": provider.pipeline_identity.as_slug(), "arguments_sha256": "fixture",
        }}}
    for user, ticket, changed in [(uuid4(), hint, 0), (owner.user_id, "wrong", 0),
                                  (owner.user_id, hint, 1), (owner.user_id, hint, 0)]:
        assert await reconcile_stopped_tryon(
            factory, job_id=job.id, owner_id=user, provider=provider, receipt_hint=ticket,
        ) == changed
    assert ((await _only_job(factory)).payload or {})["provider_effects"]["0/0"]["status"] == "ready"


async def test_prod_unavailable_before_charging_and_stale_cancel_cannot_affect_owner(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await _seed_preview_ready_user(factory)
    with pytest.raises(PreviewRefused) as exc:
        await _request(factory, owner, settings=_settings().model_copy(update={"APP_ENV": "prod"}))
    assert exc.value.reason == PreviewRefusal.PROVIDER_UNAVAILABLE and not await _jobs(factory)

    await _request(factory, owner)
    async with factory() as session:
        job = await claim_one(session, ["tryon"])
    assert job is not None
    ref = _ref(job)
    monkeypatch.setattr(tryon_activity, "AsyncSessionLocal", factory)
    for candidate in (
        TryOnClaimRef(ref.job_id, str(uuid4()), ref.asset_id, ref.attempt, ref.lease_until),
        TryOnClaimRef(ref.job_id, ref.owner_id, ref.asset_id, ref.attempt,
                      (datetime.now(UTC) + timedelta(minutes=10)).isoformat()),
    ):
        await tryon_activity.record_tryon_cancellation(candidate)
        assert await tryon_activity.execute_tryon_job(candidate) == "stale_claim"
    assert not ((await _only_job(factory)).payload or {}).get("provider_cancel_requested")


async def test_stale_upload_cannot_overwrite_or_delete_new_attempt_object(
    factory: async_sessionmaker[AsyncSession], storage: _FakeStorage,
) -> None:
    owner = await _seed_preview_ready_user(factory)
    preview = await _request(factory, owner)
    async with factory() as session:
        first = await claim_one(session, ["tryon"])
    assert first and first.lease_expires_at
    expired_at = first.lease_expires_at + timedelta(seconds=1)
    original_put = storage.put_object
    uploaded: list[str] = []

    async def finish_old_write_last(key: str, image: bytes, content_type: str) -> str:
        uploaded.append(key)
        if len(uploaded) == 1:
            async with factory.begin() as session:
                assert await recover_expired_leases(session, now=expired_at, job_type="tryon") == 1
            async with factory() as session:
                second = await claim_one(session, ["tryon"], now=expired_at)
            assert second is not None
            await _process_one(second)
            # A truly late write must not replace the bytes just published by the second attempt.
            image = b"stale-upload"
        return await original_put(key, image, content_type)

    storage.put_object = finish_old_write_last  # type: ignore[method-assign]
    await _process_one(first)
    row = await _asset(factory, preview.asset_id)
    assert len(uploaded) == len(set(uploaded)) == 2
    assert row.generation_status == "ready" and row.object_key == uploaded[1]
    assert uploaded[0] not in storage.objects and uploaded[0] in storage.deleted_keys
    assert storage.objects[uploaded[1]] != b"stale-upload"
    existing = await _request(factory, owner, settings=_settings().model_copy(update={"APP_ENV": "prod"}))
    assert existing.asset_id == row.id and existing.generation_status == "ready" and not existing.created


async def test_lost_worker_before_receipt_recovers_same_external_operation(
    factory: async_sessionmaker[AsyncSession], storage: _FakeStorage,
) -> None:
    class WorkerLost(BaseException):
        pass

    class AcceptedThenCrash(FakeTryOnProvider):
        submissions = 0
        queries = 0

        async def submit(self, key: str, request: StaticTryOnRequest) -> TryOnReceipt:
            self.submissions += 1
            raise WorkerLost

        async def query(self, key: str, request_id: str | None) -> TryOnReceipt:
            self.queries += 1
            assert request_id is None
            return TryOnReceipt(TryOnState.READY, self._ticket(key))

    owner = await _seed_preview_ready_user(factory)
    await _request(factory, owner)
    async with factory() as session:
        first = await claim_one(session, ["tryon"])
    assert first and first.lease_expires_at
    provider = AcceptedThenCrash(FakeStaticTryOn())
    with pytest.raises(WorkerLost):
        await _process_one(first, provider=provider)
    pending = (await _only_job(factory)).payload or {}
    assert pending["provider_effects"]["0/0"]["status"] == "in_flight"

    next_claim = first.lease_expires_at + timedelta(seconds=1)
    async with factory.begin() as session:
        assert await recover_expired_leases(session, now=next_claim, job_type="tryon")
    async with factory() as session:
        second = await claim_one(session, ["tryon"], now=next_claim)
    assert second is not None
    await _process_one(second, provider=provider)
    finished = await _only_job(factory)
    assert finished.status == "succeeded" and provider.submissions == provider.queries == 1
    assert ((finished.payload or {})["provider_effects"]["0/0"]["key"]
            == pending["provider_effects"]["0/0"]["key"])


async def test_explicit_cancel_receipt_survives_sql_lease_handoff(
    factory: async_sessionmaker[AsyncSession], storage: _FakeStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tryon_activity, "AsyncSessionLocal", factory)
    owner = await _seed_preview_ready_user(factory)
    await _request(factory, owner)
    async with factory() as session:
        first = await claim_one(session, ["tryon"])
    assert first and first.lease_expires_at
    ref = _ref(first)
    async with factory.begin() as session:
        claimed = await session.get(AsyncJob, first.id)
        assert claimed is not None
        claimed.payload = {**(claimed.payload or {}), "tryon_dispatched_claims": [ref.workflow_id]}
        expired = first.lease_expires_at + timedelta(seconds=1)
        assert await recover_expired_leases(session, now=expired, job_type="tryon")
    await tryon_activity.record_tryon_cancellation(ref)
    async with factory() as session:
        second = await claim_one(session, ["tryon"], now=expired)
    assert second
    await _process_one(second)
    job = await _only_job(factory)
    assert job.status == "dead" and job.last_error == "provider_cancelled"
    assert not storage.objects
