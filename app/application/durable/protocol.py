"""AG-UI 1.0 producer and independently versioned durable delivery binding."""

import base64
import hashlib
import json
import logging
import re
import struct
from collections.abc import Iterable, Iterator
from functools import cache
from pathlib import Path
from typing import Any

from google.protobuf import descriptor_pb2, descriptor_pool, json_format, message_factory
from google.protobuf.descriptor import Descriptor
from jsonschema import Draft202012Validator

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"
_OFFICIAL = CONTRACTS / "ag-ui" / "1.0"
_SCHEMA_BYTES = (_OFFICIAL / "schema.json").read_bytes()
SCHEMA_DIGEST = hashlib.sha256(_SCHEMA_BYTES).hexdigest()
if SCHEMA_DIGEST != (_OFFICIAL / "schema.sha256").read_text(encoding="ascii").strip():
    raise RuntimeError("AG-UI schema digest mismatch")
_SCHEMA = json.loads(_SCHEMA_BYTES)
_EVENTS = {
    definition["properties"]["type"]["const"]: anchor
    for anchor, definition in _SCHEMA["$defs"].items()
    if "const" in definition.get("properties", {}).get("type", {})
    and anchor.endswith("Event")
}

SSE = "text/event-stream"
STANDARD_PROTO = "application/vnd.ag-ui.event+proto"
DURABLE_PROTO = "application/vnd.durable-ag-ui.event+proto"
_MAX_BIGINT = (1 << 63) - 1
_LOG = logging.getLogger(__name__)


class ProtocolError(ValueError):
    """Safe to report to the client. Messages never include payloads."""


@cache
def _validator(anchor: str) -> Draft202012Validator:
    return Draft202012Validator(
        {**_SCHEMA, "$ref": "#/$defs/" + anchor},
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )


def _validate(value: object, anchor: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not _validator(anchor).is_valid(value):
        raise ProtocolError("value does not conform to AG-UI 1.0 " + anchor)
    return value


def validate_event(value: object) -> dict[str, Any]:
    kind = value.get("type") if isinstance(value, dict) else None
    if not isinstance(kind, str) or kind not in _EVENTS:
        raise ProtocolError("unknown AG-UI 1.0 event type")
    return _validate(value, _EVENTS[kind])


def validate_input(value: object) -> dict[str, Any]:
    return _validate(value, "RunAgentInput")


def accepts_peer_version(version: str | None) -> bool:
    """1.0 producers serve newer minors and uninterpretable declarations."""
    if version is None or version == "1.0":
        return True
    parsed = re.fullmatch(r"([0-9]+)\.[0-9]+", version)
    if parsed and parsed[1].lstrip("0") != "1":
        return False
    _LOG.warning("AG-UI peer declaration differs from producer version 1.0")
    return True


def _definition(ref: str) -> dict[str, Any]:
    definition: dict[str, Any] = _SCHEMA["$defs"][ref.removeprefix("#/$defs/")]
    return definition


@cache
def _input_properties(ref: str) -> dict[str, Any]:
    schema = _definition(ref)
    properties: dict[str, Any] = {}
    for base in schema.get("allOf", []):
        properties.update(_input_properties(base["$ref"]))
    properties.update(schema.get("properties", {}))
    return properties


_UNRECOGNISED = object()


def _receive_value(schema: dict[str, Any], value: Any) -> Any:
    """Project schema-described input objects; leave all application-owned JSON opaque."""
    if "$ref" in schema:
        ref = schema["$ref"]
        definition = _definition(ref)
        if "oneOf" in definition:
            # The input's three referenced unions are messages, content parts and part sources.
            tag = "role" if ref.endswith("/Message") else "type"
            if not isinstance(value, dict) or not isinstance(value.get(tag), str):
                raise ProtocolError("malformed AG-UI union discriminator")
            for branch in definition["oneOf"]:
                member = _definition(branch["$ref"])
                if value[tag] == member["properties"][tag]["const"]:
                    return _receive_value(branch, value)
            return _UNRECOGNISED
        if definition.get("unevaluatedProperties") is False and isinstance(value, dict):
            fields = _input_properties(ref)
            required = set(definition["required"])
            if required - value.keys():
                raise ProtocolError("missing required AG-UI input property")
            result = {}
            unknown_required = False
            for name, item in value.items():
                if name not in fields:
                    continue
                child = _receive_value(fields[name], item)
                if child is _UNRECOGNISED:
                    unknown_required |= name in required
                else:
                    result[name] = child
            if unknown_required:
                # A future source kind removes its containing media part. Known siblings
                # must still be valid before that parent disappears from the checked input.
                for name, item in result.items():
                    check = {"$defs": _SCHEMA["$defs"], **fields[name]}
                    if not Draft202012Validator(check).is_valid(item):
                        raise ProtocolError("malformed AG-UI input property")
                return _UNRECOGNISED
            return result
        return value
    if isinstance(value, list):
        # User and tool content can be either a string or an array of typed parts.
        array = next((arm for arm in schema.get("oneOf", []) if arm.get("type") == "array"), schema)
        if "items" in array:
            items = (_receive_value(array["items"], item) for item in value)
            return [item for item in items if item is not _UNRECOGNISED]
    if isinstance(value, str) and (
        ("enum" in schema and value not in schema["enum"]) or ("const" in schema and value != schema["const"])
    ):
        return _UNRECOGNISED
    return value


def receive_input(value: object) -> dict[str, Any]:
    """Apply the producer's compatibility boundary before passing input to the domain."""
    if isinstance(value, dict) and _validator("RunAgentInput").is_valid(value):
        return value
    known = _receive_value({"$ref": "#/$defs/RunAgentInput"}, value)
    result = validate_input(known)
    _LOG.warning("AG-UI input contained unrecognised material; only 1.0 fields were retained")
    return result


def negotiate_standard(accept: str | None) -> str:
    """Explicit protobuf admission wins regardless of SSE's relative quality."""
    qualities: dict[str, float] = {}
    for item in (accept or "").lower().split(","):
        media, *params = (part.strip() for part in item.split(";"))
        quality = 1.0
        for param in params:
            key, _, value = param.partition("=")
            if key.strip() == "q":
                quality = float(value) if re.fullmatch(r"(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)", value) else 0
        qualities[media] = max(quality, qualities.get(media, 0.0))
    for media in (STANDARD_PROTO, "application/*", "*/*"):
        if media in qualities:
            return STANDARD_PROTO if qualities[media] > 0 else SSE
    return SSE


def _compact(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ProtocolError("value cannot be represented as UTF-8 JSON") from exc


@cache
def _descriptors() -> descriptor_pool.DescriptorPool:
    pool = descriptor_pool.DescriptorPool()
    data = (CONTRACTS / "durable-profile" / "wire-descriptors.pb").read_bytes()
    for descriptor in descriptor_pb2.FileDescriptorSet.FromString(data).file:
        pool.Add(descriptor)
    return pool


def _varint(value: int) -> bytes:
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _embedded(field: int, payload: bytes) -> bytes:
    # A protobuf message field uses the protobuf wire's intrinsic varint length.
    # Stream frames use the separate uint32 big-endian prefix below.
    return _varint((field << 3) | 2) + _varint(len(payload)) + payload


def _ordered_message(desc: Descriptor, value: Any) -> bytes:
    """Preserve the reference encoder's map iteration order in the byte corpus.

    Protobuf libraries may reorder map entries even in deterministic mode.
    Use the generated descriptors for all fields and protobuf's scalar encoder.
    """
    cls = message_factory.GetMessageClass(desc)
    if desc.full_name == "google.protobuf.Struct":
        entries = desc.fields_by_name["fields"]
        assert entries.message_type is not None
        return b"".join(
            _embedded(entries.number, _ordered_message(entries.message_type, {"key": key, "value": child}))
            for key, child in value.items()
        )
    if desc.full_name == "google.protobuf.Value":
        if not isinstance(value, (dict, list)):
            return json_format.ParseDict(value, cls()).SerializeToString()
        field = desc.fields_by_name["struct_value" if isinstance(value, dict) else "list_value"]
        assert field.message_type is not None
        return _embedded(field.number, _ordered_message(field.message_type, value))
    if desc.full_name == "google.protobuf.ListValue":
        value = {"values": value}
    encoded = bytearray()
    for field in desc.fields:
        key = field.json_name
        if key not in value:
            continue
        child = value[key]
        if field.message_type is None:
            encoded.extend(json_format.ParseDict({key: child}, cls()).SerializeToString())
        else:
            for item in child if field.is_repeated else [child]:
                encoded.extend(_embedded(field.number, _ordered_message(field.message_type, item)))
    return bytes(encoded)


def _content_carrier(data: dict[str, Any]) -> dict[str, Any]:
    wire = data.copy()
    content = data.get("content")
    if isinstance(content, list):
        del wire["content"]
        parts = []
        for item in content:
            part = item.copy()
            kind = part.pop("type")
            if "source" in part:
                source = part["source"].copy()
                part["source"] = {source.pop("type"): source}
            parts.append({kind: part})
        wire["contentParts"] = parts
    elif data.get("role") == "activity":
        wire["activityContent"] = wire.pop("content")
    return wire


def _wire_event(event: dict[str, Any]) -> dict[str, Any]:
    fields = event.copy()
    kind: str = fields.pop("type")
    base = {"type": kind}
    for key in ("timestamp", "rawEvent", "metadata"):
        if key in fields:
            base[key] = fields.pop(key)
    if "outcome" in fields:
        outcome = fields.pop("outcome").copy()
        fields["outcome"] = outcome.pop("type")
        fields.update(outcome)
    if kind == "TOOL_CALL_RESULT":
        fields = _content_carrier(fields)
    if kind == "MESSAGES_SNAPSHOT":
        fields["messages"] = [_content_carrier(message) for message in fields["messages"]]
    if kind == "RUN_STARTED" and "input" in fields:
        source = fields["input"]
        fields["input"] = {**source, "messages": [_content_carrier(msg) for msg in source["messages"]]}
    patch_key = {"STATE_DELTA": "delta", "ACTIVITY_DELTA": "patch"}.get(kind)
    if patch_key:
        operations = []
        for operation in fields[patch_key]:
            wire = {**operation, "op": operation["op"].upper()}
            # RFC 6902 allows arbitrary extra members. "from" has no wire
            # representation for a non-string extension on add/remove/test/replace.
            if "from" in wire and not isinstance(wire["from"], str):
                del wire["from"]
            operations.append(wire)
        fields[patch_key] = operations
    arm = _descriptors().FindMessageTypeByName("ag_ui.Event").fields_by_name[kind.lower()].json_name
    return {arm: {"baseEvent": base, **fields}}


def _event_bytes(event: dict[str, Any]) -> bytes:
    return _ordered_message(_descriptors().FindMessageTypeByName("ag_ui.Event"), _wire_event(event))


def _frame(payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + payload


def encode_standard(event: dict[str, Any], media_type: str) -> bytes:
    validate_event(event)
    if media_type == SSE:
        return b"data: " + _compact(event) + b"\n\n"
    if media_type == STANDARD_PROTO:
        return _frame(_event_bytes(event))
    raise ProtocolError("unsupported standard media type")


def encode_durable(
    event: dict[str, Any],
    *,
    thread_id: str,
    run_id: str,
    seq_id: int,
    occurred_at_unix_ms: int,
    media_type: str,
    primary_domain_revision: int | None = None,
    domain_commit_id: str | None = None,
) -> bytes:
    validate_event(event)
    if not thread_id or not run_id or not 0 < seq_id <= _MAX_BIGINT:
        raise ProtocolError("invalid durable event identity")
    if event.get("threadId", thread_id) != thread_id or event.get("runId", run_id) != run_id:
        raise ProtocolError("durable event attribution mismatch")
    if not 0 <= occurred_at_unix_ms <= (1 << 53) - 1:
        raise ProtocolError("invalid occurrence time")
    meta: dict[str, Any] = {
        "envelope_version": 1,
        "thread_id": thread_id,
        "run_id": run_id,
        "occurred_at_unix_ms": occurred_at_unix_ms,
        "schema_digest": SCHEMA_DIGEST,
    }
    if primary_domain_revision is not None:
        if not 0 <= primary_domain_revision <= _MAX_BIGINT:
            raise ProtocolError("invalid primary domain revision")
        meta["primary_domain_revision"] = str(primary_domain_revision)
    if domain_commit_id is not None:
        meta["domain_commit_id"] = domain_commit_id
    if media_type == SSE:
        prefix = b"id: " + str(seq_id).encode() + b"\ndurable: " + _compact(meta)
        return prefix + b"\ndata: " + _compact(event) + b"\n\n"
    if media_type == DURABLE_PROTO:
        meta.update(seq_id=seq_id, agui_event_protobuf=base64.b64encode(_event_bytes(event)).decode("ascii"))
        cls = message_factory.GetMessageClass(_descriptors().FindMessageTypeByName("durable.agui.v1.DurableEventFrame"))
        return _frame(json_format.ParseDict(meta, cls()).SerializeToString())
    raise ProtocolError("unsupported durable media type")


def iter_frames(chunks: Iterable[bytes], *, max_frame_size: int = 16 * 1024 * 1024) -> Iterator[bytes]:
    """Split arbitrary network chunks; an incomplete header or body is a truncation."""
    buffer = bytearray()
    needed = 4
    header = True
    for chunk in chunks:
        view = memoryview(chunk)
        while view:
            count = min(needed - len(buffer), len(view))
            buffer.extend(view[:count])
            view = view[count:]
            if len(buffer) != needed:
                continue
            if header:
                needed = struct.unpack(">I", buffer)[0]
                if not 0 < needed <= max_frame_size:
                    raise ProtocolError("invalid protobuf frame length")
            else:
                yield bytes(buffer)
                needed = 4
            header = not header
            buffer.clear()
    if buffer or not header:
        raise ProtocolError("truncated protobuf stream")
