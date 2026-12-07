import hashlib
import json

import pytest

from app.application.durable.protocol import (
    CONTRACTS,
    DURABLE_PROTO,
    SCHEMA_DIGEST,
    SSE,
    STANDARD_PROTO,
    ProtocolError,
    accepts_peer_version,
    encode_durable,
    encode_standard,
    iter_frames,
    negotiate_standard,
    receive_input,
    validate_event,
    validate_input,
)

UPSTREAM = CONTRACTS / "ag-ui" / "1.0"
CORPUS = UPSTREAM / "canonical-fixtures"
WIRE = CONTRACTS / "fixtures" / "wire"


def test_freeze_integrity() -> None:
    for line in (UPSTREAM / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        expected, path = line.split("  ", 1)
        assert hashlib.sha256((UPSTREAM / path).read_bytes()).hexdigest() == expected, path
    assert SCHEMA_DIGEST == "4b5c93226838a0e72d88e6c5df20633c686c49fcb75d9be2815c6cbf9e48e71a"
    assert len({p.name.split("__")[0] for p in (CORPUS / "bytes").glob("*.bin")}) == 31


def test_upstream_bytes() -> None:
    for sample in sorted((CORPUS / "bytes").glob("*.bin")):
        anchor, filename = sample.name.removesuffix(".bin").split("__")
        source = CORPUS / "json" / anchor / "valid" / filename
        event = json.loads(source.read_bytes())
        assert list(iter_frames([encode_standard(event, STANDARD_PROTO)])) == [sample.read_bytes()], sample


@pytest.mark.parametrize("media,filename", [(SSE, "sse"), (DURABLE_PROTO, "bin")])
def test_independent_golden_frames(media: str, filename: str) -> None:
    record = json.loads((WIRE / "expected.json").read_bytes())
    assert encode_durable(
        record["event"],
        thread_id=record["thread_id"],
        run_id=record["run_id"],
        seq_id=int(record["seq_id"]),
        occurred_at_unix_ms=record["occurred_at_unix_ms"],
        media_type=media,
    ) == (WIRE / ("durable." + filename)).read_bytes()
    standard = SSE if media == SSE else STANDARD_PROTO
    assert encode_standard(record["event"], standard) == (WIRE / ("standard." + filename)).read_bytes()


def test_open_patch_extension_cannot_break_binary_binding() -> None:
    canonical = {"op": "remove", "path": "/old"}
    extended = {**canonical, "from": {"future": True}}
    original = {"type": "STATE_DELTA", "delta": [canonical]}
    event = {"type": "STATE_DELTA", "delta": [extended]}
    assert encode_standard(original, STANDARD_PROTO) == encode_standard(event, STANDARD_PROTO)
    assert json.loads(encode_standard(event, SSE).removeprefix(b"data: ")) == event


def test_chunk_boundaries_and_eof() -> None:
    frame = (WIRE / "durable.bin").read_bytes()
    stream = frame * 2
    assert list(iter_frames([bytes([b]) for b in stream])) == list(iter_frames([stream])) == [frame[4:]] * 2
    with pytest.raises(ProtocolError, match="truncated"):
        list(iter_frames([frame[:-1]]))
    with pytest.raises(ProtocolError, match="length"):
        list(iter_frames([b"\xff\xff\xff\xff"]))


def test_profile_fields_stay_outside_standard_event_and_input() -> None:
    with pytest.raises(ProtocolError):
        validate_input({"threadId": "t", "runId": "r", "messages": [], "execution": {}})
    with pytest.raises(ProtocolError):
        validate_event({"type": "TEXT_MESSAGE_END", "messageId": "m", "seq_id": 1})
    with pytest.raises(ProtocolError, match="attribution"):
        encode_durable(
            {"type": "RUN_STARTED", "threadId": "t", "runId": "another"},
            thread_id="t", run_id="r", seq_id=1, occurred_at_unix_ms=1, media_type=SSE,
        )


@pytest.mark.parametrize(
    "accept,wanted",
    [(None, SSE), (SSE, SSE), ("application/*", STANDARD_PROTO), ("*/*", STANDARD_PROTO),
     (f"{SSE};q=1,{STANDARD_PROTO};q=0.1", STANDARD_PROTO),
     (f"{STANDARD_PROTO};q=0,*/*;q=1", SSE), (DURABLE_PROTO, SSE)],
)
def test_standard_negotiation(accept: str | None, wanted: str) -> None:
    assert negotiate_standard(accept) == wanted


@pytest.mark.parametrize("version", [None, "1.0", "1.10", "future"])
def test_producer_accepts_newer_minor_or_uninterpretable_declaration(version: str | None) -> None:
    assert accepts_peer_version(version)
    assert not accepts_peer_version("2.0")


def test_forward_compatible_input_preserves_open_values() -> None:
    cases = json.loads((CONTRACTS / "fixtures/http/input-compatibility.json").read_bytes())
    assert receive_input(cases["received"]) == cases["retained"]
    for invalid in cases["malformed_messages"]:
        with pytest.raises(ProtocolError):
            receive_input({**cases["received"], "messages": [invalid]})
