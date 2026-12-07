"""Remote-job semantics for one paid, front-view render. Bytes never enter workflow history."""

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from app.application.ports.static_tryon import PipelineIdentity, StaticTryOnRequest, StaticTryOnResult


class TryOnState(StrEnum):
    ABSENT = "absent"  # Authoritative absence in the provider's idempotency namespace.
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"  # Conclusive terminal failure; unresolved provider charges belong in UNKNOWN.
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TryOnReceipt:
    state: TryOnState
    request_id: str | None = None


class TryOnProviderPort(Protocol):
    @property
    def pipeline_identity(self) -> PipelineIdentity: ...

    @property
    def idempotent_submit(self) -> bool:
        """True only when concurrent identical requests cannot duplicate the provider effect."""
        ...

    async def submit(self, key: str, request: StaticTryOnRequest) -> TryOnReceipt: ...

    async def query(self, key: str, request_id: str | None) -> TryOnReceipt: ...

    async def cancel(self, key: str, request_id: str) -> TryOnReceipt:
        """Cancel pending work when supported. An ambiguous response is UNKNOWN."""
        ...

    async def read_result(
        self, key: str, request_id: str, request: StaticTryOnRequest,
    ) -> StaticTryOnResult:
        """Read an existing result. The local renderer uses the original pixels to reconstruct it."""
        ...


def request_digest(request: StaticTryOnRequest, identity: PipelineIdentity) -> str:
    """Bind the exact images, slots and pipeline without storing images or object keys."""
    garments = (request.candidate_garment, *request.supporting_garments)
    fields = [
        identity.as_slug(), request.pose_template.value, request.view.value,
        hashlib.sha256(request.avatar_image).hexdigest(),
        [(g.slot.value, hashlib.sha256(g.image).hexdigest()) for g in garments],
    ]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
