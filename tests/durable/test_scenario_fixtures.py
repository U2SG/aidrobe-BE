import json
from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import jsonpatch
import jsonpointer
import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from app.application.durable.protocol import CONTRACTS, SCHEMA_DIGEST, validate_event, validate_input
from app.infrastructure.durable.ledger import LedgerEvent
from app.infrastructure.durable.ledger_projection import _apply, _empty

SCENARIOS = CONTRACTS / "fixtures" / "scenarios"
TRACES = [path for path in SCENARIOS.glob("*.json") if path.name != "recovery-cases.json"]
SOURCES = CONTRACTS / "ag-ui" / "1.0"
SCHEMA = json.loads((SOURCES / "schema.json").read_bytes())


@pytest.mark.parametrize("path", sorted(TRACES), ids=lambda path: path.stem)
def test_contract_trace(path: Path) -> None:
    trace = json.loads(path.read_bytes())
    check_trace(trace)
    for variant in trace.get("variants", []):
        check_trace(jsonpatch.apply_patch(trace, variant["patch"]))


def check_trace(trace: dict) -> None:
    state = _empty()
    at = defaultdict(list)
    for check in trace["expect_at_seq"]:
        at[int(check["seq_id"])].append(check)
    root = (CONTRACTS / "projections").as_uri() + "/"
    schema = json.loads((CONTRACTS / "projections" / "aidrobe.schema.json").read_bytes())
    commit_schema = json.loads((CONTRACTS / "projections" / "domain_commit_status.schema.json").read_bytes())
    commit_resource = Resource.from_contents(commit_schema)
    registry = Registry().with_resource(root + "domain_commit_status.schema.json", commit_resource)
    projection = Draft202012Validator({**schema, "$id": root + "aidrobe.schema.json"}, registry=registry)
    profile = CONTRACTS / "durable-profile/delivery-profile.schema.json"
    registry = registry.with_resource((SOURCES / "schema.json").as_uri(), Resource.from_contents(SCHEMA))
    envelope = Draft202012Validator({**json.loads(profile.read_bytes()), "$id": profile.as_uri()}, registry=registry)
    for body in trace["inputs"]:
        validate_input(body["input"])
    for seq, entry in enumerate(trace["frames"], 1):
        envelope.validate(entry)
        assert entry["seq_id"] == str(seq)
        assert entry["thread_id"] == trace["thread_id"]
        assert entry["schema_digest"] == SCHEMA_DIGEST
        event = validate_event(entry["event"])
        assert event.get("threadId", entry["thread_id"]) == entry["thread_id"]
        assert event.get("runId", entry["run_id"]) == entry["run_id"]
        commit_id = UUID(entry["domain_commit_id"]) if "domain_commit_id" in entry else None
        if commit_id and event["type"] == "STATE_SNAPSHOT":
            assert event["snapshot"]["com.example.durable"]["domain_commit"]["id"] == str(commit_id)
        frame = LedgerEvent(entry["thread_id"], seq, entry["run_id"], deepcopy(event), commit_id,
                            datetime.fromtimestamp(entry["occurred_at_unix_ms"] / 1000, UTC), b"")
        assert _apply(state, frame)
        projection.validate(state["state_projection"])
        for expected in at.pop(seq, []):
            assert jsonpointer.resolve_pointer(
                {**state, "runtime_projection": state["recovery_projection"]}, expected["pointer"]
            ) == expected["value"]
    assert not at, "expect_at_seq refers to a missing frame"


def test_upstream_positive_and_negative_schema_corpus() -> None:
    for sample in sorted((SOURCES / "canonical-fixtures" / "json").glob("*/*/*.json")):
        if sample.name.endswith(".expect.json"):
            continue
        anchor = sample.parent.parent.name
        validator = Draft202012Validator({**SCHEMA, "$ref": "#/$defs/" + anchor})
        assert validator.is_valid(json.loads(sample.read_bytes())) == (sample.parent.name == "valid"), sample


@pytest.mark.parametrize(
    "seq,valid",
    [("0", False), ("01", False), ("1", True), ("9007199254740993", True),
     ("9223372036854775807", True), ("9223372036854775808", False),
     ("9999999999999999999", False), ("10000000000000000000", False), ("1\n", False)],
)
def test_delivery_sequence_matches_bigint(seq: str, valid: bool) -> None:
    shape = json.loads((CONTRACTS / "durable-profile/delivery-profile.schema.json").read_bytes())
    validator = Draft202012Validator({"$defs": shape["$defs"], **shape["properties"]["seq_id"]})
    assert validator.is_valid(seq) == valid
