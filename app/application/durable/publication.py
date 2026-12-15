"""Aidrobe's public event ledger receives approved producer output after protocol validation."""

import json
import re
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import jsonpatch

from app.application.durable.ask_process import (
    EVIDENCE_ACTIVITY,
    PLAN_ACTIVITY,
    validate_public_evidence,
    validate_public_plan,
)
from app.application.durable.projections import may_transition, validate_projection

_CUSTOM_FIELDS = {
    "durable.frontend_tool.resolved": ("receipts", {"previous_run_id", "tool_call_id"}),
    "durable.interrupt.resolved": ("resolutions", {"interrupt_id", "status"}),
}


def _percent(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100


def authorize_public_event(event: dict[str, Any]) -> None:
    kind = event["type"]
    if (kind == "RAW" or kind.startswith("REASONING_") or "rawEvent" in event or "metadata" in event
            or (kind == "RUN_STARTED" and "input" in event)):
        raise ValueError("event requires a separate sensitive-data channel")
    # These shapes carry arbitrary provider output, tool arguments or user state.
    # Only explicit, self-contained public payloads from the product adapter qualify.
    if kind in {"MESSAGES_SNAPSHOT", "TOOL_CALL_CHUNK", "TOOL_CALL_RESULT"} or "result" in event:
        raise ValueError("unregistered public result payload")
    if kind == "RUN_FINISHED":
        for item in event.get("outcome", {}).get("interrupts", []):
            if "metadata" in item:
                raise ValueError("unapproved interrupt metadata")
    if kind == "TOOL_CALL_START" and event["toolCallName"] != "ui.focus_garment_slot":
        raise ValueError("unregistered public tool")
    if kind == "TOOL_CALL_ARGS":
        # This registered tool sends one complete validated item reference.
        try:
            pairs = json.loads(event["delta"], object_pairs_hook=list)
            if not isinstance(pairs, list) or len(pairs) != 1 or not isinstance(pairs[0], tuple):
                raise ValueError
            key, item = pairs[0]
            if key != "item_id" or not isinstance(item, str):
                raise ValueError
            UUID(item)
        except (TypeError, ValueError) as exc:
            raise ValueError("unapproved public tool arguments") from exc
    activities = {"agent.progress", "aidrobe.import", "aidrobe.tryon", PLAN_ACTIVITY, EVIDENCE_ACTIVITY}
    if kind.startswith("ACTIVITY_") and event["activityType"] not in activities:
        raise ValueError("unregistered public activity")
    if kind == "ACTIVITY_SNAPSHOT":
        value = event["content"]
        if event["activityType"] == PLAN_ACTIVITY:
            validate_public_plan(value)
            return
        if event["activityType"] == EVIDENCE_ACTIVITY:
            validate_public_evidence(value)
            return
        if set(value) - {"stage", "progress", "resource_id"}:
            raise ValueError("unapproved activity fields")
        if not isinstance(value.get("stage"), str) or not re.fullmatch(r"[a-z0-9_]{1,64}", value["stage"]):
            raise ValueError("invalid activity stage")
        if "progress" in value and not _percent(value["progress"]):
            raise ValueError("invalid activity progress")
        if "resource_id" in value and not isinstance(value["resource_id"], str):
            raise ValueError("invalid activity resource")
    if kind == "ACTIVITY_DELTA":
        if event["activityType"] in {PLAN_ACTIVITY, EVIDENCE_ACTIVITY}:
            raise ValueError("public Ask observations require full validated snapshots")
        for change in event["patch"]:
            if (set(change) != {"op", "path", "value"} or change["op"] not in {"replace", "add"}
                    or change["path"] != "/progress" or not _percent(change["value"])):
                raise ValueError("unapproved activity patch")
    if kind == "STATE_SNAPSHOT":
        validate_projection(event["snapshot"])
    if kind != "CUSTOM":
        return
    spec = _CUSTOM_FIELDS.get(event["name"])
    if spec is None:
        raise ValueError("unregistered public event")
    key, fields = spec
    value = event["value"]
    expected = {key, "previous_run_id"} if key == "resolutions" else {key}
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("invalid public receipt")
    if key == "resolutions" and not isinstance(value["previous_run_id"], str):
        raise ValueError("invalid interrupt parent")
    if not isinstance(value[key], list) or not value[key]:
        raise ValueError("empty public receipt")
    for entry in value[key]:
        if not isinstance(entry, dict) or any(not isinstance(v, str) for v in entry.values()):
            raise ValueError("invalid receipt fields")
        expected_fields = fields
        if key == "receipts" and "status" in entry:
            if entry["status"] not in {"failed", "declined"}:
                raise ValueError("invalid frontend receipt status")
            expected_fields = fields | {"status"}
        if set(entry) != expected_fields:
            raise ValueError("invalid receipt fields")
        if key == "resolutions" and entry["status"] not in {"resolved", "cancelled"}:
            raise ValueError("invalid interrupt status")


def checked_patch(state: dict[str, Any], operations: Sequence[dict[str, Any]]) -> dict[str, Any]:
    if not 0 < len(operations) <= 64:
        raise ValueError("invalid public patch size")
    # Validate every observable operand. A malicious value added then removed must never escape in a public delta.
    for index, op in enumerate(operations):
        verb = op["op"]
        keys = ({"op", "path", "value"} if verb in {"add", "replace", "test"} else
                {"op", "path", "from"} if verb in {"move", "copy"} else {"op", "path"})
        if set(op) != keys:
            raise ValueError("unexpected public patch operand")
        try:
            updated = jsonpatch.apply_patch(state, [op], in_place=False)
        except (jsonpatch.JsonPatchException, jsonpatch.JsonPointerException, LookupError, ValueError,
                TypeError) as exc:
            raise ValueError("patch has no valid projection base") from exc
        # An atomic patch may remove and then restore a required field. Other
        # restrictions still apply to intermediate values exposed on the wire.
        state = validate_projection(updated, partial=index < len(operations) - 1)
    return state


def next_projection(state: dict[str, Any] | None, event: dict[str, Any]) -> dict[str, Any]:
    """Compute the public state against the Thread-locked authoritative projection head."""
    if event["type"] == "STATE_SNAPSHOT":
        updated = validate_projection(event["snapshot"])
    elif event["type"] == "STATE_DELTA" and state is not None:
        updated = checked_patch(state, event["delta"])
    else:
        raise ValueError("delta requires an authoritative snapshot")
    previous = (state or {}).get("com.example.durable", {}).get("domain_commit")
    current = updated["com.example.durable"].get("domain_commit")
    if current is None and (updated["aidrobe"]["item_ids"] or "answer_id" in updated["aidrobe"]):
        raise ValueError("business data requires a domain commit")
    if previous and current is None:
        raise ValueError("domain commit cannot disappear from the projection")
    if state is not None and previous and current and previous["id"] == current["id"]:
        if previous["domain_revisions"] != current["domain_revisions"] or state["aidrobe"] != updated["aidrobe"]:
            raise ValueError("immutable domain revisions changed")
        before, after = previous["status"], current["status"]
        if before != after and not may_transition(before, after):
            raise ValueError("illegal public domain commit transition")
    return updated
