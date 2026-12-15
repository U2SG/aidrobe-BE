from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession

try:
    from arq.connections import RedisSettings, create_pool
except ImportError:  # arq is optional at runtime
    RedisSettings = None  # type: ignore[assignment, misc]
    create_pool = None  # type: ignore[assignment]

from app.application.ports.avatar_detection import PersonFrameDetectorPort
from app.application.ports.avatar_preparation import AvatarPreparationPort
from app.application.ports.embedding import EmbeddingPort
from app.application.ports.image_cutout import ImageCutoutPort
from app.application.ports.llm import LlmPort, LlmResponseRetrievalPort
from app.application.ports.llm_context import current_ask_execution_policy
from app.application.ports.ocr import OcrPort
from app.application.ports.static_tryon import StaticTryOnPort
from app.application.ports.sts_token import StsTokenPort
from app.application.ports.visual_quality_gate import VisualQualityGatePort
from app.application.ports.weather import WeatherPort
from app.config.settings import get_settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.importers.router import RoutedLinkParser
from app.infrastructure.persistence.repositories.user_repo import SqlAlchemyUserRepository
from app.infrastructure.push.apns_provider import ApnsProvider
from app.infrastructure.storage.local_storage import LocalObjectStorage
from app.infrastructure.storage.s3_storage import S3ObjectStorage
from app.infrastructure.vision.fake_image_gen import FakeImageGeneration
from app.infrastructure.vision.fake_vision import FakeVision
from app.infrastructure.vision.qwen_vision import QwenVision
from app.infrastructure.vision.rate_limit import InMemoryVisionRateLimiter
from app.infrastructure.vision.wanx_image_gen import WanxImageGeneration
from app.infrastructure.weather.openweather import OpenWeatherProvider
from app.infrastructure.weather.qweather import QWeatherProvider

_vision_rate_limiter: InMemoryVisionRateLimiter | None = None


def user_repository(session: AsyncSession) -> SqlAlchemyUserRepository:
    return SqlAlchemyUserRepository(session)


def object_storage() -> LocalObjectStorage | S3ObjectStorage:
    settings = get_settings()
    if settings.STORAGE_PROVIDER == "local":
        return LocalObjectStorage(
            base_url=settings.LOCAL_STORAGE_BASE_URL,
            storage_root=settings.LOCAL_STORAGE_ROOT,
        )
    if settings.STORAGE_PROVIDER == "s3":
        return S3ObjectStorage(settings)
    if settings.STORAGE_PROVIDER == "aliyun_oss":
        # Lazy import — `oss2` is an optional runtime dep loaded only when
        # the operator actually selects this provider, so dev without the
        # SDK installed still works.
        from app.infrastructure.storage.aliyun_oss import AliyunOssStorage

        return AliyunOssStorage(settings)  # type: ignore[return-value]
    raise ValueError(f"Unsupported storage provider: {settings.STORAGE_PROVIDER}")


def sts_provider() -> StsTokenPort:
    """Phase E5 — STS issuer for client-direct OSS uploads. Returns Fake in
    dev / test (no Aliyun SDK round-trip), real Aliyun provider in prod."""
    settings = get_settings()
    if settings.APP_ENV in ("dev", "test") or not settings.ALIYUN_STS_ROLE_ARN:
        from app.infrastructure.storage.fake_sts import FakeStsProvider

        return FakeStsProvider()
    from app.infrastructure.storage.aliyun_sts import AliyunStsProvider

    return AliyunStsProvider(settings)


def vision_service() -> FakeVision | QwenVision:
    settings = get_settings()
    if settings.VISION_PROVIDER == "fake":
        return FakeVision()
    if settings.VISION_PROVIDER == "qwen":
        return QwenVision(settings)
    raise ValueError(f"Unsupported vision provider: {settings.VISION_PROVIDER}")


def image_generation_service() -> FakeImageGeneration | WanxImageGeneration:
    # Reuse the vision provider switch: qwen → wanx image edit, else fake.
    settings = get_settings()
    if settings.VISION_PROVIDER == "qwen":
        return WanxImageGeneration(settings)
    return FakeImageGeneration()


def image_cutout_service() -> ImageCutoutPort:
    """V4 item cutout provider. ``fake`` (default, no key, returns the source
    unchanged) or ``openai`` (gpt-image-2 product-shot). Lazy-imported so the
    httpx adapter is only loaded when selected."""
    from app.infrastructure.vision.fake_image_cutout import FakeImageCutout
    from app.infrastructure.vision.openai_image_cutout import OpenAIImageCutout

    settings = get_settings()
    if settings.IMAGE_CUTOUT_PROVIDER == "openai":
        return OpenAIImageCutout(settings)
    return FakeImageCutout()


def person_frame_detector() -> PersonFrameDetectorPort:
    """V3-012 — what measures a photo for avatar candidate detection.

    ``unavailable`` (default) determines nothing, so material stays ``pending``:
    unassessed, never offered, never rejected. ``human_seg`` runs the local
    rembg/u2net_human_seg model — no third party and no network, which is what
    lets this look at real user photos at all (CLAUDE.md forbids sending them to
    a provider during development loops, and a hosted vision API would also be a
    provider choice, i.e. a human gate).

    Lazy-imported to match ``image_cutout_service`` / ``ocr_service``, and here
    it also matters that merely selecting the default never touches PIL or the
    optional segmentation extras.
    """
    from app.infrastructure.vision.person_frame_detector import (
        MaskPersonFrameDetector,
        UnavailablePersonFrameDetector,
    )

    settings = get_settings()
    if settings.AVATAR_PERSON_DETECTOR == "human_seg":
        return MaskPersonFrameDetector()
    return UnavailablePersonFrameDetector()


def avatar_preparation() -> AvatarPreparationPort:
    """V3-013 — what builds canonical avatar assets from a consented photo.

    One adapter, and that is the P0 answer rather than a placeholder: contract
    §6.4 restricts development and CI to fake/recorded adapters, and selecting a
    production provider is an explicit human gate (V3-016). `FakeAvatarPreparation`
    is local and deterministic, so no user photo leaves the machine and no call is
    billed — the same constraint `person_frame_detector` is written to.

    Unlike that selector there is deliberately no `unavailable` default here. A
    detector that determines nothing leaves material `pending`, which is a
    meaningful state; a preparation that prepares nothing would leave every user
    stuck in `preparing`, so the honest default is the adapter that works.

    Lazy-imported to match its siblings — selecting it must not pull PIL into an
    app that never prepares an avatar.
    """
    from app.infrastructure.vision.fake_avatar_preparation import FakeAvatarPreparation

    return FakeAvatarPreparation()


def static_tryon() -> StaticTryOnPort:
    """V3-016 — what renders a static try-on preview.

    One adapter, and that is the P0 answer rather than a placeholder: contract
    §6.4 restricts development and CI to fake/recorded adapters, and selecting a
    production provider is this feature's explicit human gate ("Production
    provider selection is out of scope"). `FakeStaticTryOn` is local and
    deterministic, so no avatar render leaves the machine and no call is billed —
    the same constraint `avatar_preparation` is written to.

    No settings branch, for the same reason as `avatar_preparation`: there is
    nothing to branch to, and a `STATIC_TRYON_PROVIDER` knob with one legal value
    would advertise a choice the human gate has not been asked about yet.

    **Callers ask the returned port for its `pipeline_identity`** rather than
    reading adapter constants themselves — that is what keeps contract §6.3's
    cache key naming the pipeline that will actually answer the job, without any
    module above the infrastructure line importing an adapter (V3-016
    acceptance 1). See `app/application/ports/static_tryon.py`.

    Lazy-imported to match its siblings — selecting it must not pull PIL into an
    app that never renders a preview.
    """
    from app.infrastructure.vision.fake_static_tryon import FakeStaticTryOn

    return FakeStaticTryOn()


def visual_quality_gate() -> VisualQualityGatePort:
    """V3-018 — what decides whether a rendered preview may be shown.

    One adapter, and that is the P0 answer for the same reason as
    `static_tryon` above: this feature's human gate is "final visual quality
    threshold requires benchmark review before production", so a knob offering
    alternative checkers would advertise a choice that review has not been
    asked about yet. `FakeVisualQualityGate` is local and deterministic; no
    render leaves the machine and no call is billed.

    Lazy-imported to match its siblings — selecting it must not pull PIL into
    an app that never gates a render.
    """
    from app.infrastructure.vision.fake_visual_quality_gate import FakeVisualQualityGate

    return FakeVisualQualityGate()


def ocr_service() -> OcrPort:
    """M18 — OCR provider for receipt / order-screenshot / shopping-email imports.

    Mirrors ``vision_service``: ``fake`` in dev/test (no key required), ``qwen``
    for the real Qwen-VL OCR endpoint. Lazy-imported so the optional providers
    are only loaded when selected.
    """
    from app.infrastructure.ocr.fake_ocr import FakeOcr
    from app.infrastructure.ocr.qwen_ocr import QwenOcr

    settings = get_settings()
    if settings.OCR_PROVIDER == "fake":
        return FakeOcr()
    if settings.OCR_PROVIDER == "qwen":
        return QwenOcr(settings)
    raise ValueError(f"Unsupported OCR provider: {settings.OCR_PROVIDER}")


def vision_rate_limiter() -> InMemoryVisionRateLimiter:
    global _vision_rate_limiter
    settings = get_settings()
    if _vision_rate_limiter is None:
        _vision_rate_limiter = InMemoryVisionRateLimiter(settings.VISION_MAX_CALLS_PER_USER_HOUR)
    return _vision_rate_limiter


def link_parser() -> RoutedLinkParser:
    return RoutedLinkParser(get_settings())


def weather_service() -> WeatherPort | None:
    settings = get_settings()
    if settings.WEATHER_PROVIDER == "none":
        return None
    if settings.WEATHER_PROVIDER == "qweather":
        return QWeatherProvider(settings, get_redis_client())
    if settings.WEATHER_PROVIDER == "openweather":
        return OpenWeatherProvider(settings, get_redis_client())
    raise ValueError(f"Unsupported weather provider: {settings.WEATHER_PROVIDER}")


def llm_service() -> LlmPort:
    from app.infrastructure.llm.openai_llm import NoOpLlm, OpenAiLlm
    from app.infrastructure.llm.qwen_llm import QwenLlm

    settings = get_settings()
    policy = current_ask_execution_policy()
    provider = policy.provider if policy is not None else settings.LLM_PROVIDER
    model = policy.model if policy is not None else None
    if provider == "none":
        return NoOpLlm()
    if provider == "openai":
        return OpenAiLlm(settings, model=model)
    if provider == "qwen":
        return QwenLlm(settings, model=model)
    raise ValueError(f"Unsupported LLM provider: {provider}")


def llm_response_retriever(provider: str) -> LlmResponseRetrievalPort | None:
    """Resolve the provider's optional read-only response retrieval capability.

    The durable runtime asks for a capability by the provider recorded with the
    original request. Switching the active generation provider does not change
    which adapter owns that response ID.
    """
    if provider == "openai":
        from app.infrastructure.llm.openai_llm import OpenAiLlm

        return OpenAiLlm(get_settings())
    return None


def embedding_service() -> EmbeddingPort:
    from app.infrastructure.embedding.clip_embedder import ClipEmbedder
    from app.infrastructure.embedding.fake_embedding import FakeEmbedding
    from app.infrastructure.embedding.remote_clip_embedding import RemoteClipEmbedding

    settings = get_settings()
    if settings.EMBEDDING_PROVIDER == "fake":
        return FakeEmbedding()
    if settings.EMBEDDING_PROVIDER in {"clip", "open_clip"}:
        return ClipEmbedder(settings)
    if settings.EMBEDDING_PROVIDER == "remote_clip":
        return RemoteClipEmbedding(settings)
    raise ValueError(f"Unsupported embedding provider: {settings.EMBEDDING_PROVIDER}")


def push_provider() -> ApnsProvider:
    return ApnsProvider(get_settings())


async def arq_pool():  # type: ignore[no-untyped-def]
    """Lazy-initialized ARQ Redis pool for enqueuing jobs from endpoints.

    Returns None when arq is not installed.
    """
    if create_pool is None or RedisSettings is None:
        return None
    settings = get_settings()
    return await create_pool(_redis_settings_from_url(settings.ARQ_REDIS_URL))


def _redis_settings_from_url(url: str):  # type: ignore[no-untyped-def]
    if RedisSettings is None:
        return None
    parsed = urlparse(url)
    return RedisSettings(
        host=parsed.hostname or "localhost",
        port=parsed.port or 6379,
        database=int((parsed.path or "/0").lstrip("/") or "0"),
        password=parsed.password,
        ssl=parsed.scheme == "rediss",
    )
