"""Public wire validation and stable platform identities."""
import base64
import hashlib
import json
import re
import secrets
import time
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator

from app.application.durable.protocol import ProtocolError, accepts_peer_version, receive_input

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
INT64_MAX = 2**63 - 1
TERMINAL = frozenset({"completed", "cancelled", "failed", "interrupted"})


class Refusal(Exception):
    def __init__(self, status: int, code: str, message: str, **data: Any):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.data = data


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def new_id() -> str:
    # RFC 9562 UUIDv7, including Python 3.12 deployments.
    now_ms = time.time_ns() // 1_000_000
    bits = (now_ms << 80) | (7 << 76) | (secrets.randbits(12) << 64) | (2 << 62) | secrets.randbits(62)
    return str(UUID(int=bits))


def path_id(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", value):
        return value
    return "~" + base64.urlsafe_b64encode(value.encode()).rstrip(b"=").decode()


def from_path(value: str) -> str:
    if value.startswith("~"):
        try:
            raw = base64.b64decode(value[1:] + "=" * (-len(value[1:]) % 4), altchars=b"-_", validate=True)
            decoded = raw.decode()
            if path_id(decoded) != value:
                raise ValueError
            value = decoded
        except ValueError as exc:
            raise Refusal(422, "invalid_identifier", "Invalid opaque ID path encoding") from exc
    return check_id(value)


def check_id(value: str) -> str:
    if not value or len(value.encode()) > 512 or "\x00" in value:
        raise Refusal(422, "invalid_identifier", "IDs must fit in 512 UTF-8 bytes")
    return value


def cursor(value: str) -> int:
    if not re.fullmatch(r"0|[1-9][0-9]{0,18}", value) or int(value) > INT64_MAX:
        raise Refusal(422, "invalid_cursor", "Expected an unsigned decimal PostgreSQL BIGINT")
    return int(value)


@lru_cache
def public_schemas() -> dict[str, Any]:
    path = CONTRACTS / "durable-profile/api.openapi.yaml"
    return dict(json.loads(path.read_text(encoding="utf-8"))["components"]["schemas"])


@lru_cache
def public_validator(name: str) -> Draft202012Validator:
    # RunAgentInput is separately validated by the frozen official validator.
    schema = dict(public_schemas()[name])
    if name == "DurableRunRequest":
        schema["properties"] = {**schema["properties"], "input": {"type": "object"}}
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def validate_body(name: str, value: Any) -> dict[str, Any]:
    if not public_validator(name).is_valid(value) or not isinstance(value, dict):
        raise Refusal(422, "invalid_request", f"Body does not conform to {name}")
    return value


def run_request(
    body: dict[str, Any], match_headers: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], int | None]:
    try:
        run_input = receive_input(body["input"])
    except ProtocolError as exc:
        raise Refusal(422, "invalid_run_input", "Input violates the pinned AG-UI schema") from exc
    for key in ("threadId", "runId", "parentRunId"):
        if key in run_input:
            check_id(run_input[key])
    if not accepts_peer_version(run_input.get("protocolVersion")):
        raise Refusal(409, "incompatible_protocol", "Supported protocol version is 1.0")
    conditions: list[dict[str, Any]] = body.get("execution", {}).get("domain_preconditions", [])
    if len(conditions) > 1 or any(p["aggregate_type"] != "ask_conversation" for p in conditions):
        raise Refusal(422, "unsupported_precondition", "This adapter accepts one Ask conversation precondition")
    if any(p["expected_revision"] > 2**53 - 1 for p in conditions):
        raise Refusal(422, "invalid_revision", "Revision exceeds safe JSON integer range")
    expected_revision = None
    if match_headers:
        tag = re.fullmatch(r'"(0|[1-9][0-9]{0,15})"', match_headers[0]) if len(match_headers) == 1 else None
        if tag is None or int(tag[1]) > 2**53 - 1:
            raise Refusal(412, "precondition_mismatch", "If-Match requires one strong decimal revision ETag")
        expected_revision = int(tag[1])
        if conditions and expected_revision != conditions[0]["expected_revision"]:
            raise Refusal(412, "precondition_mismatch", "If-Match must agree with the identified aggregate")
    return run_input, conditions, expected_revision


@lru_cache
def frontend_catalog() -> list[dict[str, Any]]:
    path = CONTRACTS / "durable-profile/frontend-tools.json"
    return list(json.loads(path.read_text(encoding="utf-8")))
