"""Materialize a bounded, exact prefix. An unsupported event stays in the replay tail."""

import hashlib
from copy import deepcopy
from typing import Any
from uuid import UUID

import jsonpatch
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.answer_delivery import SNAPSHOT_REF, AnswerSpan, is_answer_span
from app.application.durable.projections import validate_projection
from app.infrastructure.durable import ledger_telemetry as otel
from app.infrastructure.durable.ledger import (
    LedgerEvent,
    LedgerIntegrityError,
    SnapshotUnavailable,
    ThreadUnavailable,
    canonical_bytes,
    read_page,
    save_snapshot,
    set_tenant,
)

_MAX_REBUILD_EVENTS = 2048
_MAX_REBUILD_BYTES = 4 * 1024 * 1024
_MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
_FIELDS = ("through_seq_id", "projection_version", "state_projection", "messages_projection",
           "domain_watermarks", "recovery_projection")


def _empty() -> dict[str, Any]:
    return {"through_seq_id": 0, "projection_version": "1", "domain_watermarks": {},
            "state_projection": {"com.example.durable": {"projection_version": 1}, "aidrobe": {"item_ids": []}},
            "messages_projection": [], "recovery_projection": {"runs": {}}}


def _apply(snapshot: dict[str, Any], frame: LedgerEvent) -> bool:
    event = frame.payload
    kind = event["type"]
    runs = snapshot["recovery_projection"]["runs"]
    if kind == "RUN_STARTED":
        runs[frame.run_id] = {"status": "running", "parentRunId": event.get("parentRunId"),
                              "activities": {}, "tools": {}, "subagents": {}, "steps": {}, "interrupts": {}}
        return True
    run = runs.get(frame.run_id)
    if run is None:
        return False
    if kind == "STATE_SNAPSHOT":
        snapshot["state_projection"] = validate_projection(event["snapshot"])
    elif kind == "STATE_DELTA":
        updated = jsonpatch.apply_patch(snapshot["state_projection"], event["delta"])
        snapshot["state_projection"] = validate_projection(updated)
    elif kind == "MESSAGES_SNAPSHOT":
        snapshot["messages_projection"] = event["messages"]
    elif kind in {"TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"}:
        messages = snapshot["messages_projection"]
        message = next((item for item in messages if item["id"] == event["messageId"]), None)
        if kind == "TEXT_MESSAGE_START":
            if message is not None:
                return False
            message = {"id": event["messageId"], "role": event.get("role", "assistant"), "content": ""}
            for key in ("name", "subagentRunId"):
                if key in event:
                    message[key] = event[key]
            messages.append(message)
            run.setdefault("openMessages", []).append(event["messageId"])
        elif message is None or event["messageId"] not in run.get("openMessages", []):
            return False
        elif kind == "TEXT_MESSAGE_CONTENT":
            if SNAPSHOT_REF in message:
                return False
            message["content"] += event["delta"]
        else:
            run["openMessages"].remove(event["messageId"])
    elif is_answer_span(event):
        span = AnswerSpan.parse(event)
        message = next((item for item in snapshot["messages_projection"] if item["id"] == span.message_id), None)
        if (message is None or span.message_id not in run.get("openMessages", [])
                or message.get("role") != "assistant" or message.get("content") != ""
                or frame.domain_commit_id is None):
            return False
        reference = span.snapshot_ref(frame.run_id, frame.domain_commit_id)
        previous = message.get(SNAPSHOT_REF)
        if previous is None:
            if span.start != 0:
                return False
        elif not isinstance(previous, dict) or {**reference, "through": span.start} != previous:
            return False
        message[SNAPSHOT_REF] = reference
    elif kind == "ACTIVITY_SNAPSHOT":
        activity_id = event["messageId"]
        if event.get("replace", True) or activity_id not in run["activities"]:
            run["activities"][activity_id] = event
    elif kind == "ACTIVITY_DELTA":
        activity = run["activities"].get(event["messageId"])
        if not activity or activity["activityType"] != event["activityType"]:
            return False
        activity["content"] = jsonpatch.apply_patch(activity["content"], event["patch"])
    elif kind.startswith("SUBAGENT_"):
        invocation = run["subagents"].setdefault(event["subagentRunId"], {})
        invocation.update(event)
    elif kind in {"STEP_STARTED", "STEP_FINISHED"}:
        run["steps"][event["stepName"]] = kind
    elif kind == "TOOL_CALL_START":
        run["tools"][event["toolCallId"]] = {**event, "args": "", "status": "streaming"}
    elif kind in {"TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"}:
        tool = run["tools"].get(event["toolCallId"])
        if not tool:
            return False
        if kind == "TOOL_CALL_ARGS":
            tool["args"] += event["delta"]
        elif kind == "TOOL_CALL_END":
            tool["status"] = "pending"
        else:
            tool.update(status="completed", result=event)
            snapshot["messages_projection"].append({"id": event["messageId"], "role": "tool",
                                                  "toolCallId": event["toolCallId"], "content": event["content"]})
    elif kind == "RUN_FINISHED":
        outcome = event.get("outcome", {"type": "success"})
        run.update(status={"interrupt": "interrupted", "cancelled": "cancelled", "success": "completed"}
                   .get(outcome["type"], "unknown"), outcome=outcome)
        for item in outcome.get("interrupts", []):
            run["interrupts"][item["id"]] = item
    elif kind == "CUSTOM" and event["name"] == "durable.frontend_tool.resolved":
        receipts = event["value"]["receipts"]
        for receipt in receipts:
            prior = runs.get(receipt["previous_run_id"])
            if prior is None or receipt["tool_call_id"] not in prior["tools"]:
                return False
        for receipt in receipts:
            prior = runs[receipt["previous_run_id"]]
            call = receipt["tool_call_id"]
            prior["tools"][call].update(status=receipt.get("status", "completed"), receipt_run_id=frame.run_id)
            pending = prior.get("outcome", {}).get("pendingToolCallIds", [])
            if call in pending:
                pending.remove(call)
    elif kind == "CUSTOM" and event["name"] == "durable.interrupt.resolved":
        change = event["value"]
        prior = runs.get(change["previous_run_id"])
        if prior is None or any(r["interrupt_id"] not in prior["interrupts"] for r in change["resolutions"]):
            return False
        for resolution in change["resolutions"]:
            prior["interrupts"][resolution["interrupt_id"]].update(
                status=resolution["status"], resume_run_id=frame.run_id
            )
    elif kind == "RUN_ERROR":
        run.update(status="failed", error=event)
    else:
        # No safe compaction for arbitrary plugin events, opaque reasoning or implicit chunk boundaries.
        return False
    if kind in {"STATE_SNAPSHOT", "STATE_DELTA"}:
        state = snapshot["state_projection"]
        if not isinstance(state, dict):
            raise SnapshotUnavailable("invalid domain projection")
        commit = state.get("com.example.durable", {}).get("domain_commit", {})
        for revision in commit.get("domain_revisions", []):
            snapshot["domain_watermarks"].setdefault(revision["aggregate_type"], {})[revision["aggregate_id"]] = (
                revision["revision"]
            )
    return True


def _snapshot_wire_size(snapshot: dict[str, Any], encoded_size: int) -> int:
    # References are small on disk, but their owner-visible prefixes must
    # still fit the same bounded snapshot. Six bytes per code point safely
    # covers UTF-8 and JSON escapes, including controls.
    reference_size = 0
    for message in snapshot["messages_projection"]:
        if SNAPSHOT_REF not in message:
            continue
        reference = message[SNAPSHOT_REF]
        through = reference.get("through") if isinstance(reference, dict) else None
        if type(through) is not int or through < 0:
            raise SnapshotUnavailable("invalid snapshot reference")
        reference_size += 6 * through
    return encoded_size + reference_size


async def verify_archive_replay(
    session: AsyncSession, tenant_id: UUID, thread_id: str, after: int, frames: list[LedgerEvent],
) -> None:
    """Replay exactly the range about to leave PostgreSQL from its last verified base."""
    args = {"tenant": tenant_id, "thread": thread_id, "after": after}
    if after == 0:
        snapshot = _empty()
    else:
        base = (await session.execute(text("""
            SELECT snapshot,snapshot_sha256 FROM agent_archive_replay_heads
            WHERE tenant_id=:tenant AND thread_id=:thread AND through_seq_id=:after
        """), args)).mappings().one_or_none()
        if base is None:
            raise SnapshotUnavailable("missing archive replay base")
        snapshot = base["snapshot"]
        if hashlib.sha256(canonical_bytes(snapshot)).digest() != base["snapshot_sha256"]:
            raise LedgerIntegrityError("archive replay base checksum mismatch")
    for frame in frames:
        if frame.seq_id != snapshot["through_seq_id"] + 1 or not _apply(snapshot, frame):
            raise SnapshotUnavailable("archive prefix cannot be replayed")
        snapshot["through_seq_id"] = frame.seq_id
    encoded = canonical_bytes(snapshot)
    if _snapshot_wire_size(snapshot, len(encoded)) > _MAX_SNAPSHOT_BYTES:
        raise SnapshotUnavailable("archive replay state exceeds snapshot size limit")
    digest = hashlib.sha256(encoded).digest()
    saved = await session.scalar(text("""
        SELECT projection_sha256 FROM agent_thread_snapshots WHERE tenant_id=:tenant AND thread_id=:thread
          AND through_seq_id=:seq AND recovery_projection IS NOT NULL
    """), {**args, "seq": snapshot["through_seq_id"]})
    if saved is not None and saved != digest:
        raise LedgerIntegrityError("archive replay disagrees with online snapshot")
    # One bounded replay base per Thread; a small DELETE budget must not
    # create one permanent copy of the complete projection every few events.
    await session.execute(text("""
        INSERT INTO agent_archive_replay_heads(tenant_id,thread_id,through_seq_id,snapshot,snapshot_sha256)
        VALUES (:tenant,:thread,:seq,CAST(:state AS jsonb),:digest)
        ON CONFLICT (tenant_id,thread_id) DO UPDATE SET through_seq_id=excluded.through_seq_id,
          snapshot=excluded.snapshot,snapshot_sha256=excluded.snapshot_sha256
    """), {**args, "seq": snapshot["through_seq_id"], "state": encoded.decode("utf-8"), "digest": digest})


@otel.tracer.start_as_current_span("durable.recovery.snapshot", record_exception=False, set_status_on_exception=False)
async def rebuild(session: AsyncSession, tenant_id: UUID, thread_id: str) -> dict[str, Any]:
    await set_tenant(session, tenant_id)
    args = {"tenant": tenant_id, "thread": thread_id}
    # Bounded rebuild prevents retention moving under us. No session is held while streaming to a client.
    thread = (await session.execute(text("""
        SELECT archived_through_seq,latest_seq_id FROM agent_threads
        WHERE tenant_id=:tenant AND thread_id=:thread AND status='active' FOR SHARE
    """), args)).one_or_none()
    if thread is None:
        raise ThreadUnavailable("thread unavailable")
    row = (await session.execute(text("""
        SELECT * FROM agent_thread_snapshots
        WHERE tenant_id=:tenant AND thread_id=:thread AND recovery_projection IS NOT NULL
        ORDER BY through_seq_id DESC LIMIT 1
    """), args)).mappings().first()
    snapshot = _empty() if row is None else deepcopy({name: row[name] for name in _FIELDS})
    if row is not None and hashlib.sha256(canonical_bytes(snapshot)).digest() != row["projection_sha256"]:
        raise LedgerIntegrityError("snapshot checksum mismatch")
    cursor = int(snapshot["through_seq_id"])
    if cursor < thread.archived_through_seq:
        raise SnapshotUnavailable("verified resync base unavailable")
    through = min(thread.latest_seq_id, cursor + _MAX_REBUILD_EVENTS)
    consumed = 0
    while cursor < through and consumed < _MAX_REBUILD_BYTES:
        page = await read_page(session, tenant_id, thread_id, cursor, through_seq=through, limit=32)
        for event in page:
            consumed += len(canonical_bytes(event.payload))
            try:
                applied = _apply(snapshot, event)
            except (ValueError, TypeError, KeyError, jsonpatch.JsonPatchException) as exc:
                raise SnapshotUnavailable("invalid projection or patch") from exc
            if not applied:
                through = cursor
                break
            cursor = event.seq_id
            if consumed >= _MAX_REBUILD_BYTES:
                break
    snapshot["through_seq_id"] = cursor
    if _snapshot_wire_size(snapshot, len(canonical_bytes(snapshot))) > _MAX_SNAPSHOT_BYTES:
        if row is None:
            return _empty()
        return {name: row[name] for name in _FIELDS}
    if row is None or cursor != row["through_seq_id"]:
        await save_snapshot(session, tenant_id, thread_id, **snapshot)
    otel.snapshot_lag.record(thread.latest_seq_id - cursor)
    return snapshot
