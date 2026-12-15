"""Provider-specific HTTP correlation headers for Durable Ask diagnostics."""
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from app.application.ports.llm_context import current_provider_correlation_id


@dataclass(frozen=True)
class ProviderRequestIdentity:
    execution_id: str | None
    client_request_id: str | None
    headers: dict[str, str]
    request_attempt_id: UUID | None = None


def provider_request_identity(
    provider: Literal["qwen", "openai"], endpoint: str,
) -> ProviderRequestIdentity:
    """Build provider-supported correlation headers without changing request bodies.

    DashScope Chat uses one stable business ID across all model rounds. OpenAI's
    X-Client-Request-Id identifies an individual HTTP request, so generate a
    fresh UUID for each call and correlate it in application logs.
    """
    execution_id = current_provider_correlation_id()
    if execution_id is None:
        return ProviderRequestIdentity(None, None, {})

    request_attempt_id = uuid4()
    if provider == "openai":
        client_request_id = str(uuid4())
        return ProviderRequestIdentity(
            execution_id, client_request_id, {"X-Client-Request-Id": client_request_id}, request_attempt_id,
        )

    host = (urlsplit(endpoint).hostname or "").lower()
    is_dashscope = (
        host == "dashscope.aliyuncs.com"
        or host.endswith(".dashscope.aliyuncs.com")
        or host.endswith(".maas.aliyuncs.com")
    )
    headers = {"X-DashScope-Custom-Data": execution_id} if is_dashscope else {}
    return ProviderRequestIdentity(execution_id, None, headers, request_attempt_id)
