"""C3 — outfit board worker integration tests.

Cover:
- enqueue idempotency on (outfit_id, layout_version) and asset-only fallback
- drain happy path: claim → render → upload → asset.completed → mark_succeeded
- render exception → mark_failed; asset stays processing until dead, then failed
- payload-shape validation
- asset_not_found short-circuits
"""

from __future__ import annotations

import io
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.infrastructure.persistence.models.async_job import AsyncJob
from app.infrastructure.persistence.models.outfit_visual import OutfitVisualAsset
from app.infrastructure.persistence.models.user import User
from app.infrastructure.workers import _visual_asset_runtime, outfit_board_worker
from app.infrastructure.workers.job_runtime import (
    JOB_STATUS_DEAD,
    JOB_STATUS_QUEUED,
    JOB_STATUS_SUCCEEDED,
)
from app.infrastructure.workers.outfit_board_worker import (
    JOB_TYPE,
    drain_outfit_board_jobs,
    enqueue_outfit_board,
)


@pytest_asyncio.fixture
async def patched_session_factory(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Point the shared visual-asset runtime's module-level `AsyncSessionLocal`
    at the testcontainers DB."""
    engine = create_async_engine(postgres_url, future=True)
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(_visual_asset_runtime, "AsyncSessionLocal", factory)
    try:
        yield factory
    finally:
        await engine.dispose()


class _FakeStorage:
    """Deterministic stand-in for object storage; returns a stable URL keyed
    by the input key so assertions can reason about it."""

    async def put_object(self, key: str, data: bytes, content_type: str) -> str:
        return f"https://fake-storage/{key}"


def _patch_storage(monkeypatch: pytest.MonkeyPatch, storage: Any) -> None:
    monkeypatch.setattr("app.bootstrap.container.object_storage", lambda: storage)


def _patch_renderer_to_skip_io(monkeypatch: pytest.MonkeyPatch, *, approved: bool = True) -> None:
    """Skip the heavy PIL render path — we don't need actual JPEG bytes to
    prove the worker's state-machine semantics."""

    async def _fake_render(
        snapshot: _visual_asset_runtime.VisualAssetSnapshot,
    ) -> tuple[str, str] | _visual_asset_runtime.QualityRejection:
        if not approved:
            return _visual_asset_runtime.QualityRejection({"reason": "review_rejected"})
        from app.bootstrap.container import object_storage

        storage = object_storage()
        key = f"{snapshot.user_id}/outfit_boards/{snapshot.id}.jpg"
        url = await storage.put_object(key, b"\xff\xd8\xff\xe0", "image/jpeg")
        return url, key

    monkeypatch.setattr(outfit_board_worker, "_render_and_upload", _fake_render)


async def _seed_asset(
    factory: async_sessionmaker[AsyncSession],
    *,
    input_snapshot: dict[str, Any] | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    user_id = uuid.uuid4()
    async with factory() as s:
        s.add(User(id=user_id))
        # Flush user before child to guarantee FK-safe insert ordering.
        await s.flush()
        asset = OutfitVisualAsset(
            user_id=user_id,
            generation_status="queued",
            visual_type="outfit_board",
            input_snapshot=input_snapshot or {"item_list": []},
        )
        s.add(asset)
        await s.flush()
        asset_id = asset.id
        await s.commit()
    return user_id, asset_id


async def test_enqueue_idempotent_per_outfit_and_layout(
    patched_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, asset_id = await _seed_asset(patched_session_factory)
    outfit_id = uuid.uuid4()

    async with patched_session_factory() as s:
        first, inserted_first = await enqueue_outfit_board(
            s,
            asset_id=asset_id,
            layout_version="v1",
            outfit_id=outfit_id,
            user_id=user_id,
        )
        second, inserted_second = await enqueue_outfit_board(
            s,
            asset_id=asset_id,
            layout_version="v1",
            outfit_id=outfit_id,
            user_id=user_id,
        )
        await s.commit()

    assert inserted_first is True
    assert inserted_second is False
    assert first.id == second.id

    # Different layout_version → separate job.
    async with patched_session_factory() as s:
        third, inserted_third = await enqueue_outfit_board(
            s,
            asset_id=asset_id,
            layout_version="v2",
            outfit_id=outfit_id,
            user_id=user_id,
        )
        await s.commit()
    assert inserted_third is True
    assert third.id != first.id


async def test_enqueue_falls_back_to_asset_key_when_no_outfit(
    patched_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, asset_id = await _seed_asset(patched_session_factory)
    async with patched_session_factory() as s:
        job, inserted = await enqueue_outfit_board(
            s,
            asset_id=asset_id,
            layout_version="v1",
            outfit_id=None,
            user_id=user_id,
        )
        await s.commit()
    assert inserted is True
    assert job.idempotency_key == f"outfit_board:asset:{asset_id}"


@pytest.mark.parametrize("approved", [True, False])
async def test_drain_finalizes_reviewed_render(
    patched_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    approved: bool,
) -> None:
    _patch_storage(monkeypatch, _FakeStorage())
    _patch_renderer_to_skip_io(monkeypatch, approved=approved)

    user_id, asset_id = await _seed_asset(patched_session_factory)
    async with patched_session_factory() as s:
        job, _ = await enqueue_outfit_board(
            s,
            asset_id=asset_id,
            layout_version="v1",
            outfit_id=uuid.uuid4(),
            user_id=user_id,
        )
        await s.commit()
        job_id = job.id

    processed = await drain_outfit_board_jobs(ctx=None)
    assert processed == 1

    async with patched_session_factory() as s:
        finalized = await s.get(AsyncJob, job_id)
        assert finalized is not None
        assert finalized.status == JOB_STATUS_SUCCEEDED
        assert finalized.lease_expires_at is None

        asset = await s.get(OutfitVisualAsset, asset_id)
        assert asset is not None
        if approved:
            assert asset.generation_status == "completed"
            assert asset.image_url is not None
            assert asset.image_url.endswith(f"{asset_id}.jpg")
        else:
            assert asset.generation_status == "rejected_by_quality_gate"
            assert asset.image_url is None
            assert asset.object_key is None
            assert asset.quality_signals == {"reason": "review_rejected"}


async def test_drain_marks_failed_and_keeps_asset_processing_until_dead(
    patched_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Render exception on first attempt: job goes back to queued; the read
    model stays at 'processing' (not 'failed') so a successful retry can
    still complete it. Only on dead does the asset land on 'failed'."""

    async def _exploding_render(snapshot: _visual_asset_runtime.VisualAssetSnapshot) -> str:
        raise RuntimeError("S3 down")

    monkeypatch.setattr(outfit_board_worker, "_render_and_upload", _exploding_render)

    user_id, asset_id = await _seed_asset(patched_session_factory)
    async with patched_session_factory() as s:
        from app.infrastructure.workers.job_runtime import enqueue

        job, _ = await enqueue(
            s,
            job_type=JOB_TYPE,
            idempotency_key=f"outfit_board:test:{asset_id}",
            payload={
                "asset_id": str(asset_id),
                "layout_version": "v1",
                "outfit_id": None,
            },
            user_id=user_id,
            target_id=asset_id,
            max_attempts=2,
        )
        await s.commit()
        job_id = job.id

    # 1st drain: queued → running → fail → queued (attempt=1)
    await drain_outfit_board_jobs(ctx=None)
    async with patched_session_factory() as s:
        row = await s.get(AsyncJob, job_id)
        assert row is not None
        assert row.status == JOB_STATUS_QUEUED
        assert row.attempts == 1
        # Asset stays at processing — retry can still succeed.
        asset = await s.get(OutfitVisualAsset, asset_id)
        assert asset is not None
        assert asset.generation_status == "processing"

        # Force backoff into the past so we can re-claim immediately.
        from datetime import UTC, datetime, timedelta

        row.next_run_at = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()

    # 2nd drain: claim (attempt=2) → fail → dead (attempts == max_attempts)
    await drain_outfit_board_jobs(ctx=None)
    async with patched_session_factory() as s:
        final = await s.get(AsyncJob, job_id)
        assert final is not None
        assert final.status == JOB_STATUS_DEAD
        # Asset now reflects terminal failure.
        asset = await s.get(OutfitVisualAsset, asset_id)
        assert asset is not None
        assert asset.generation_status == "failed"
        assert asset.error_message == "S3 down"


@pytest.mark.parametrize(("http_status", "expected_job", "expected_asset", "expected_code"), [
    (401, JOB_STATUS_DEAD, "failed", "image_provider_auth_failed"),
    (403, JOB_STATUS_DEAD, "failed", "image_provider_auth_failed"),
    (429, JOB_STATUS_QUEUED, "processing", None),
    (503, JOB_STATUS_QUEUED, "processing", None),
])
async def test_generated_board_auth_failure_is_terminal_but_transient_errors_retry(
    patched_session_factory, monkeypatch, http_status, expected_job, expected_asset, expected_code,
):
    async def render(snapshot):
        request = httpx.Request("POST", "https://api.openai.com/v1/images/edits")
        response = httpx.Response(http_status, request=request)
        response.raise_for_status()

    monkeypatch.setattr(outfit_board_worker, "_render_and_upload", render)
    owner, asset_id = await _seed_asset(patched_session_factory, input_snapshot={"item_list": [], "generate": True})
    async with patched_session_factory() as session:
        job, _ = await enqueue_outfit_board(session, asset_id=asset_id, user_id=owner, layout_version="v1")
        job_id = job.id
        await session.commit()

    assert await drain_outfit_board_jobs(ctx=None) == 1
    async with patched_session_factory() as session:
        job = await session.get(AsyncJob, job_id)
        asset = await session.get(OutfitVisualAsset, asset_id)
        assert job.status == expected_job and job.attempts == 1 and job.max_attempts == 3
        assert asset.generation_status == expected_asset and asset.error_code == expected_code
        assert asset.image_url is None and asset.object_key is None
        if expected_code:
            assert job.last_error == asset.error_message == "Image generation service authorization failed"
            assert job.lease_expires_at is None


async def test_drain_skips_when_asset_disappeared(
    patched_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale job pointing at a deleted asset should not crash drain; the job
    is failed with `asset_not_found`."""
    _patch_storage(monkeypatch, _FakeStorage())
    _patch_renderer_to_skip_io(monkeypatch)

    async with patched_session_factory() as s:
        from app.infrastructure.workers.job_runtime import enqueue

        bogus_asset_id = uuid.uuid4()
        job, _ = await enqueue(
            s,
            job_type=JOB_TYPE,
            idempotency_key=f"outfit_board:bogus:{bogus_asset_id}",
            payload={
                "asset_id": str(bogus_asset_id),
                "layout_version": "v1",
                "outfit_id": None,
            },
        )
        await s.commit()
        job_id = job.id

    processed = await drain_outfit_board_jobs(ctx=None)
    assert processed == 1

    async with patched_session_factory() as s:
        final = await s.get(AsyncJob, job_id)
        assert final is not None
        assert final.status == JOB_STATUS_QUEUED
        assert final.last_error == "asset_not_found"


async def test_drain_skips_invalid_payload(
    patched_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Missing asset_id must surface as a structured failure, not a crash."""
    from app.infrastructure.workers.job_runtime import enqueue

    async with patched_session_factory() as s:
        job, _ = await enqueue(
            s,
            job_type=JOB_TYPE,
            idempotency_key=f"outfit_board:bad:{uuid.uuid4()}",
            payload={"layout_version": "v1"},  # missing asset_id
        )
        await s.commit()
        job_id = job.id

    processed = await drain_outfit_board_jobs(ctx=None)
    assert processed == 1

    async with patched_session_factory() as s:
        final = await s.get(AsyncJob, job_id)
        assert final is not None
        assert final.status == JOB_STATUS_QUEUED
        assert final.last_error == "missing asset_id in payload"


def test_idempotency_key_with_outfit() -> None:
    outfit_id = uuid.UUID("22222222-2222-2222-2222-222222222222")
    asset_id = uuid.UUID("33333333-3333-3333-3333-333333333333")
    key = outfit_board_worker._idempotency_key(outfit_id=outfit_id, asset_id=asset_id, layout_version="v1")
    assert key == "outfit_board:22222222-2222-2222-2222-222222222222:v1"


def test_idempotency_key_without_outfit_uses_asset() -> None:
    asset_id = uuid.UUID("44444444-4444-4444-4444-444444444444")
    key = outfit_board_worker._idempotency_key(outfit_id=None, asset_id=asset_id, layout_version="v1")
    assert key == "outfit_board:asset:44444444-4444-4444-4444-444444444444"


def test_drain_constants_are_sane() -> None:
    assert 1 <= outfit_board_worker.MAX_DRAIN_PER_TICK <= 50
    assert outfit_board_worker.JOB_TYPE == "outfit_board"


def _png_bytes() -> bytes:
    image = Image.new("RGBA", (4, 4), (255, 0, 0, 255))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


class _RenderStorage:
    def __init__(self) -> None:
        self.get_calls: list[str] = []
        self.put_calls: list[str] = []

    async def get_object(self, key: str) -> bytes:
        self.get_calls.append(key)
        return _png_bytes()

    async def put_object(self, key: str, data: bytes, content_type: str) -> str:
        self.put_calls.append(key)
        return f"https://fake-storage/{key}"


async def test_render_prefers_object_key_without_http_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = _RenderStorage()
    _patch_storage(monkeypatch, storage)

    async def _unexpected_download(url: str):
        raise AssertionError(f"HTTP fallback must not run for durable object keys: {url}")

    monkeypatch.setattr(outfit_board_worker, "_download_image", _unexpected_download)
    snapshot = _visual_asset_runtime.VisualAssetSnapshot(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        input_snapshot={
            "item_list": [
                {
                    "role": "top",
                    "category": "top",
                    "cutout_object_key": "users/u/items/i/cutout.png",
                }
            ]
        },
    )

    result = await outfit_board_worker._render_and_upload(snapshot)
    assert result is not None
    url, object_key = result

    assert storage.get_calls == ["users/u/items/i/cutout.png"]
    assert storage.put_calls == [object_key]
    assert url.endswith(object_key)


async def test_render_keeps_legacy_url_only_snapshot_compatible(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = _RenderStorage()
    _patch_storage(monkeypatch, storage)
    downloads: list[str] = []

    async def _fake_download(url: str):
        downloads.append(url)
        return Image.new("RGBA", (4, 4), (0, 0, 255, 255))

    monkeypatch.setattr(outfit_board_worker, "_download_image", _fake_download)
    snapshot = _visual_asset_runtime.VisualAssetSnapshot(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        input_snapshot={
            "item_list": [
                {
                    "role": "bottom",
                    "category": "bottom",
                    "thumbnail_url": "https://external.example/bottom.jpg",
                }
            ]
        },
    )

    await outfit_board_worker._render_and_upload(snapshot)

    assert storage.get_calls == []
    assert downloads == ["https://external.example/bottom.jpg"]


async def test_generated_outfit_uses_original_shoe_reference_and_only_uploads_on_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _RenderStorage()
    _patch_storage(monkeypatch, storage)
    settings = outfit_board_worker.get_settings().model_copy(
        update={"ENABLE_ITEM_CUTOUT": True, "IMAGE_CUTOUT_PROVIDER": "openai"}
    )
    monkeypatch.setattr(outfit_board_worker, "get_settings", lambda: settings)

    async def generate(images: list[bytes], garments: list[str], *, emphasize_shoe_details: bool) -> bytes:
        assert len(images) == 1
        assert garments == ["shoes: White sneakers (white)"]
        return _png_bytes()

    async def check_outfit(sources: list[bytes], generated: bytes, *, garments: list[str]) -> dict[str, object]:
        expected = ["generated-shoes.png", "original-shoes.jpg"]
        assert storage.get_calls == expected
        assert len(sources) == 1
        assert generated == _png_bytes()
        return {"accepted": True, "minor_differences": []}

    async def reject_footwear(source: bytes, generated: bytes) -> dict[str, object]:
        return {"accepted": False, "minor_differences": ["sole is grey"]}

    class FakeProvider:
        render_outfit = staticmethod(generate)
        matches_outfit_photo = staticmethod(check_outfit)
        matches_outfit_footwear = staticmethod(reject_footwear)

    monkeypatch.setattr(outfit_board_worker, "OpenAIImageCutout", lambda _: FakeProvider())
    monkeypatch.setattr(outfit_board_worker, "QwenVision", lambda _: FakeProvider())
    snapshot = _visual_asset_runtime.VisualAssetSnapshot(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        input_snapshot={
            "generate": True,
            "item_list": [
                {
                    "role": "shoes",
                    "title": "White sneakers",
                    "color": "white",
                    "cutout_object_key": "generated-shoes.png",
                    "review_object_key": "original-shoes.jpg",
                },
            ],
        },
    )

    rejection = await outfit_board_worker._render_and_upload(snapshot)
    assert isinstance(rejection, _visual_asset_runtime.QualityRejection)
    assert rejection.signals["reason"] == "review_rejected"
    reviews = rejection.signals["reviews"]
    assert len(reviews) == 2  # the shoe-emphasis retry ran
    assert reviews[0]["footwear"] == {"accepted": False, "minor_differences": ["sole is grey"]}
    assert storage.put_calls == []


@pytest.mark.parametrize("image_provider", ["openai", "gemini"])
async def test_generated_outfit_keeps_review_signals_when_it_passes(
    monkeypatch: pytest.MonkeyPatch, image_provider: str,
) -> None:
    storage = _RenderStorage()
    _patch_storage(monkeypatch, storage)
    settings = outfit_board_worker.get_settings().model_copy(
        update={"ENABLE_ITEM_CUTOUT": True, "IMAGE_CUTOUT_PROVIDER": "openai"}
    )
    monkeypatch.setattr(outfit_board_worker, "get_settings", lambda: settings)
    outfit_review = {"accepted": True, "minor_differences": ["pocket flap is narrower"]}
    footwear_review = {"accepted": True, "minor_differences": []}

    async def generate(images: list[bytes], garments: list[str], *, emphasize_shoe_details: bool) -> bytes:
        return _png_bytes()

    async def check_outfit(sources: list[bytes], generated: bytes, *, garments: list[str]) -> dict[str, object]:
        return outfit_review

    async def check_footwear(source: bytes, generated: bytes) -> dict[str, object]:
        return footwear_review

    class FakeProvider:
        render_outfit = staticmethod(generate)
        matches_outfit_photo = staticmethod(check_outfit)
        matches_outfit_footwear = staticmethod(check_footwear)

    def selected_provider(_):
        return FakeProvider()

    def unexpected_provider(_):
        raise AssertionError("renderer must not silently switch providers")

    monkeypatch.setattr(outfit_board_worker, "OpenAIImageCutout",
                        selected_provider if image_provider == "openai" else unexpected_provider)
    monkeypatch.setattr(outfit_board_worker, "GeminiOutfitImage",
                        selected_provider if image_provider == "gemini" else unexpected_provider)
    monkeypatch.setattr(outfit_board_worker, "QwenVision", lambda _: FakeProvider())
    snapshot = _visual_asset_runtime.VisualAssetSnapshot(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        input_snapshot={
            "generate": True,
            **({"image_provider": "gemini", "image_model": settings.GEMINI_OUTFIT_IMAGE_MODEL,
                "image_size": settings.GEMINI_OUTFIT_IMAGE_SIZE} if image_provider == "gemini" else {}),
            "item_list": [
                {
                    "role": "shoes",
                    "title": "White sneakers",
                    "cutout_object_key": "generated-shoes.png",
                    "review_object_key": "original-shoes.jpg",
                },
            ],
        },
    )

    rendered = await outfit_board_worker._render_and_upload(snapshot)

    assert isinstance(rendered, _visual_asset_runtime.ReviewedRender)
    assert rendered.signals == {
        "garments": ["shoes: White sneakers"],
        "reviews": [{"outfit": outfit_review, "footwear": footwear_review}],
    }
    assert len(storage.put_calls) == 1


@pytest.mark.parametrize(("crop_side", "expected_reference"), [(300, "crop"), (130, "cutout")])
async def test_generated_outfit_drops_shoe_crop_too_small_to_show_details(
    monkeypatch: pytest.MonkeyPatch, crop_side: int, expected_reference: str
) -> None:
    def image_bytes(size: tuple[int, int], color: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", size, color).save(buf, format="PNG")
        return buf.getvalue()

    objects = {
        "generated-shoes.png": image_bytes((600, 500), (255, 255, 255)),
        "original-shoes.jpg": image_bytes((crop_side, crop_side), (0, 0, 0)),
    }

    class SizedStorage(_RenderStorage):
        async def get_object(self, key: str) -> bytes:
            return objects[key]

    _patch_storage(monkeypatch, SizedStorage())
    settings = outfit_board_worker.get_settings().model_copy(
        update={"ENABLE_ITEM_CUTOUT": True, "IMAGE_CUTOUT_PROVIDER": "openai"}
    )
    monkeypatch.setattr(outfit_board_worker, "get_settings", lambda: settings)
    seen: dict[str, bytes] = {}

    async def generate(images: list[bytes], garments: list[str], *, emphasize_shoe_details: bool) -> bytes:
        seen["generation"] = images[0]
        return _png_bytes()

    async def check_outfit(sources: list[bytes], generated: bytes, *, garments: list[str]) -> dict[str, object]:
        return {"accepted": True, "minor_differences": []}

    async def check_footwear(source: bytes, generated: bytes) -> dict[str, object]:
        seen["footwear"] = source
        return {"accepted": True, "minor_differences": []}

    class FakeProvider:
        render_outfit = staticmethod(generate)
        matches_outfit_photo = staticmethod(check_outfit)
        matches_outfit_footwear = staticmethod(check_footwear)

    monkeypatch.setattr(outfit_board_worker, "OpenAIImageCutout", lambda _: FakeProvider())
    monkeypatch.setattr(outfit_board_worker, "QwenVision", lambda _: FakeProvider())
    snapshot = _visual_asset_runtime.VisualAssetSnapshot(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        input_snapshot={
            "generate": True,
            "item_list": [
                {
                    "role": "shoes",
                    "title": "White sneakers",
                    "cutout_object_key": "generated-shoes.png",
                    "review_object_key": "original-shoes.jpg",
                },
            ],
        },
    )

    await outfit_board_worker._render_and_upload(snapshot)

    # The crop is black and the cutout white, so the frame's colour says which one was sent.
    for frame in (seen["generation"], seen["footwear"]):
        corner = Image.open(io.BytesIO(frame)).convert("RGB").getpixel((0, 0))
        assert (corner == (255, 255, 255)) == (expected_reference == "cutout"), corner


async def test_download_image_rejects_unsafe_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.infrastructure.importers import external_http

    async_client = httpx.AsyncClient
    fetches: list[str] = []

    async def resolve(host: str, port: int) -> str:
        if host == "169.254.169.254":
            raise external_http.InvalidExternalSource("External URL must resolve to public addresses")
        return "203.0.114.2"

    async def handler(request: httpx.Request) -> httpx.Response:
        fetches.append(f"{request.url.scheme}://{request.headers['host']}{request.url.path}")
        return httpx.Response(302, request=request, headers={"location": "http://169.254.169.254/meta"})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(handler), **kwargs)
    )
    monkeypatch.setattr(external_http, "_resolve_public_address", resolve)

    assert await outfit_board_worker._download_image("https://images.example/top.jpg") is None
    assert fetches == ["https://images.example/top.jpg"]


async def test_load_snapshot_image_raises_for_unreadable_object_without_fallback() -> None:
    class _FailingStorage:
        async def get_object(self, key: str) -> bytes:
            raise RuntimeError("storage unavailable")

    with pytest.raises(RuntimeError, match="storage unavailable"):
        await outfit_board_worker._load_snapshot_image(
            _FailingStorage(),
            object_key="users/u/items/i/cutout.png",
            fallback_url=None,
            user_id=uuid.uuid4(),
        )


async def test_load_snapshot_image_reads_own_bucket_url_from_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    # Seen locally (2026-11-14): items stored as our own public URL with no key
    # were fetched over HTTP, blocked by the SSRF guard (localhost) and drawn
    # as placeholders. Our own bucket is read by key instead.
    from app.config.settings import Settings

    user_id = uuid.uuid4()
    monkeypatch.setattr(
        outfit_board_worker,
        "get_settings",
        lambda: Settings(STORAGE_PROVIDER="s3", S3_BUCKET="aidrobe", S3_ENDPOINT_URL="http://localhost:9000"),
    )
    png = io.BytesIO()
    Image.new("RGBA", (4, 4), (255, 0, 0, 255)).save(png, format="PNG")
    reads: list[str] = []

    class _Storage:
        async def get_object(self, key: str) -> bytes:
            reads.append(key)
            return png.getvalue()

    async def _no_download(url: str) -> None:
        raise AssertionError(f"must not fetch {url} over HTTP")

    monkeypatch.setattr(outfit_board_worker, "_download_image", _no_download)
    image = await outfit_board_worker._load_snapshot_image(
        _Storage(),
        object_key=None,
        fallback_url=f"http://localhost:9000/aidrobe/users/{user_id}/wardrobe/x/top.jpg",
        user_id=user_id,
    )

    assert image is not None
    assert reads == [f"users/{user_id}/wardrobe/x/top.jpg"]


def test_used_slots_are_centred_as_a_group() -> None:
    # top + bottom + shoes only: v1 left the outerwear band and the bag column empty.
    layout = outfit_board_worker.LAYOUT
    boxes = outfit_board_worker.centered_boxes([layout["top"], layout["bottom"], layout["shoes"]])
    left = min(x for x, _, _, _ in boxes)
    right = max(x + w for x, _, w, _ in boxes)
    top = min(y for _, y, _, _ in boxes)
    bottom = max(y + h for _, y, _, h in boxes)

    assert abs(left - (outfit_board_worker.CANVAS_W - right)) <= 1
    assert abs(top - (outfit_board_worker.CANVAS_H - bottom)) <= 1
    # sizes unchanged
    assert [(w, h) for _, _, w, h in boxes] == [(280, 280), (320, 280), (240, 100)]
