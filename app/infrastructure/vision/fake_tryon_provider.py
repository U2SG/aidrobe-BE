"""Local contract adapter. Its ticket names a deterministic computation and has no external cost."""

import hashlib
import hmac
import re

from app.application.ports.static_tryon import PipelineIdentity, StaticTryOnPort, StaticTryOnRequest, StaticTryOnResult
from app.application.ports.tryon_provider import TryOnReceipt, TryOnState


class FakeTryOnProvider:
    idempotent_submit = True

    def __init__(self, renderer: StaticTryOnPort) -> None:
        self.renderer = renderer

    @property
    def pipeline_identity(self) -> PipelineIdentity:
        return self.renderer.pipeline_identity

    @staticmethod
    def _ticket(key: str) -> str:
        return "local-" + hashlib.sha256(key.encode()).hexdigest()

    async def submit(self, key: str, request: StaticTryOnRequest) -> TryOnReceipt:
        return TryOnReceipt(TryOnState.READY, self._ticket(key))

    async def query(self, key: str, request_id: str | None) -> TryOnReceipt:
        if request_id is None:
            # Issuing a local ticket has zero external effects. It can be reissued after process loss.
            return TryOnReceipt(TryOnState.ABSENT)
        if request_id != self._ticket(key):
            return TryOnReceipt(TryOnState.UNKNOWN)
        return TryOnReceipt(TryOnState.READY, request_id)

    async def cancel(self, key: str, request_id: str) -> TryOnReceipt:
        return await self.query(key, request_id)

    async def read_result(self, key: str, request_id: str, request: StaticTryOnRequest) -> StaticTryOnResult:
        if request_id != self._ticket(key):
            raise ValueError("invalid_local_ticket")
        return await self.renderer.render(request)


def verify_fake_callback(
    raw_body: bytes, *, signed_at: str, signature: str, secret: bytes, now: int,
) -> str:
    """Contract fixture only. A valid callback is a polling hint for one opaque provider ticket.

    The signer covers timestamp + '.' + exact body (ASCII ticket), never a parsed/reserialized object.
    No callback status is authoritative. Production needs the selected vendor's signing contract.
    """
    if (not secret or not re.fullmatch(r"[0-9]{1,12}", signed_at)
            or abs(now - int(signed_at)) > 300 or not re.fullmatch(rb"local-[0-9a-f]{64}", raw_body)
            or not re.fullmatch(r"[0-9a-f]{64}", signature)):
        raise ValueError("invalid_tryon_callback")
    expected = hmac.digest(secret, signed_at.encode("ascii") + b"." + raw_body, "sha256").hex()
    if not hmac.compare_digest(expected, signature):
        raise ValueError("invalid_tryon_callback")
    return raw_body.decode("ascii")
