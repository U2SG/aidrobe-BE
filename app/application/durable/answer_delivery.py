"""Internal references to a committed, owner-visible Ask answer.

These events are never sent as CUSTOM events to clients. The HTTP delivery
boundary resolves them to standard AG-UI text deltas. The ledger, outbox,
snapshots and archive retain references and offsets, not another prose copy.
"""
import hashlib
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

SPAN_NAME = "durable.internal.canonical_answer_span.v1"
CAPABILITY = "aidrobe.canonical_answer_stream/1"
READER_CAPABILITY = "aidrobe.canonical_answer_reader/1"
SNAPSHOT_REF = "_canonical_answer"
SPAN_CHARS = 512
SPAN_BATCH_COUNT = 8
MAX_ANSWER_BYTES = 64 * 1024


@dataclass(frozen=True)
class AnswerSource:
    sha256: str
    chars: int

    def as_dict(self) -> dict[str, Any]:
        return {"sha256": self.sha256, "chars": self.chars}

    @classmethod
    def parse(cls, value: object) -> "AnswerSource":
        if (not isinstance(value, dict) or set(value) != {"sha256", "chars"}
                or not isinstance(value["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])
                or type(value["chars"]) is not int or not 0 < value["chars"] <= MAX_ANSWER_BYTES):
            raise ValueError("invalid canonical answer source")
        return cls(value["sha256"], value["chars"])

    @classmethod
    def from_text(cls, answer: str) -> "AnswerSource | None":
        if not answer or "\x00" in answer:
            return None
        try:
            raw = answer.encode("utf-8")
        except UnicodeEncodeError:
            return None
        if len(raw) > MAX_ANSWER_BYTES:
            return None
        return cls(hashlib.sha256(raw).hexdigest(), len(answer))

    def matches(self, answer: str) -> bool:
        return self.from_text(answer) == self


def is_answer_span(event: dict[str, Any]) -> bool:
    return event.get("type") == "CUSTOM" and event.get("name") == SPAN_NAME


def uuid_string(value: object) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("invalid canonical answer identity")
    return value


@dataclass(frozen=True)
class AnswerSpan:
    message_id: str
    answer_id: str
    source: AnswerSource
    start: int
    end: int

    @classmethod
    def parse(cls, event: dict[str, Any]) -> "AnswerSpan":
        value = event.get("value")
        if (not is_answer_span(event) or set(event) != {"type", "name", "value"}
                or not isinstance(value, dict)
                or set(value) != {"message_id", "answer_id", "source", "start", "end"}):
            raise ValueError("invalid internal answer span")
        message = value["message_id"]
        source = AnswerSource.parse(value["source"])
        start, end = value["start"], value["end"]
        if (not isinstance(message, str) or not 0 < len(message) <= 512 or "\x00" in message
                or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= source.chars or end - start > SPAN_CHARS):
            raise ValueError("invalid internal answer bounds")
        return cls(message, uuid_string(value["answer_id"]), source, start, end)

    def event(self) -> dict[str, Any]:
        return {"type": "CUSTOM", "name": SPAN_NAME, "value": {
            "message_id": self.message_id, "answer_id": self.answer_id,
            "source": self.source.as_dict(), "start": self.start, "end": self.end,
        }}

    def snapshot_ref(self, run_id: str, commit_id: UUID) -> dict[str, Any]:
        return {"run_id": run_id, "commit_id": str(commit_id), "answer_id": self.answer_id,
                "source": self.source.as_dict(), "through": self.end}
