import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client
from temporalio.worker import Worker

from app.infrastructure.durable import tryon_activity
from app.infrastructure.durable.tryon_workflow import TryOnJobWorkflow
from app.infrastructure.workers.job_runtime import claim_one
from tests.services.test_tryon_provider_effect import _ref
from tests.services.test_v3_static_preview_jobs import (
    _asset,
    _FakeStorage,
    _only_job,
    _request,
    _seed_preview_ready_user,
)
from tests.services.test_v3_static_preview_jobs import (
    factory as factory,
)
from tests.services.test_v3_static_preview_jobs import (
    storage as storage,
)

pytestmark = pytest.mark.skipif(os.getenv("LIVE_DURABLE_RECOVERY") != "1", reason="requires dedicated CI Temporal")


async def test_repeated_temporal_dispatch_consumes_one_admitted_product_job(
    factory: async_sessionmaker[AsyncSession], storage: _FakeStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = "tryon-test-" + uuid4().hex
    monkeypatch.setenv("TEMPORAL_TASK_QUEUE", queue)
    monkeypatch.setattr(tryon_activity, "AsyncSessionLocal", factory)
    address = os.environ["TEMPORAL_ADDRESS"]
    client = await Client.connect(address)
    owner = await _seed_preview_ready_user(factory)
    preview = await _request(factory, owner)
    async with factory() as session:
        job = await claim_one(session, ["tryon"])
    assert job is not None
    ref = _ref(job)
    # Lose the start acknowledgement while the worker is offline and redeliver the same claim.
    await tryon_activity.dispatch_tryon_claim(address, job)
    await tryon_activity.dispatch_tryon_claim(address, job)
    handle = client.get_workflow_handle(ref.workflow_id)
    async with Worker(
        client, task_queue=queue, workflows=[TryOnJobWorkflow],
        activities=[tryon_activity.execute_tryon_job, tryon_activity.record_tryon_cancellation],
    ), asyncio.timeout(60):
        assert await handle.result() == "succeeded"
    persisted = await _only_job(factory)
    assert persisted.attempts == 1
    assert set((persisted.payload or {})["provider_effects"]) == {"0/0"}
    assert (await _asset(factory, preview.asset_id)).generation_status == "ready"
