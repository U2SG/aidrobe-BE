"""Transactional admission, continuation ownership, and access-scoped reads."""
import json
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.material_scope import SCOPE_KEY, read_material_scope
from app.application.ask.materials import (
    MaterialInputError,
    has_reference_image,
    image_materials_available,
    multi_image_materials_available,
    reference_images,
)
from app.application.durable.control import (
    TERMINAL,
    Refusal,
    fingerprint,
    frontend_catalog,
    json_text,
    new_id,
    path_id,
)
from app.application.durable.plugin import DomainRejected, ask_turn_from_input
from app.config.settings import get_settings
from app.infrastructure.durable.ledger import PendingEvent, append_batch, set_tenant
from app.infrastructure.durable.material_scope import load_retained_materials, source_pointer
from app.infrastructure.durable.observations import attach_watch, stage_event
from app.infrastructure.durable.region import require_home as require_home


def require_generation(row: dict[str, Any], supplied: str | None) -> None:
    if supplied is not None and supplied != str(row["thread_generation"]):
        url = f"/platform/v1/threads/{path_id(row['thread_id'])}/snapshot"
        raise Refusal(410, "cursor_expired", "Install the current Thread snapshot", snapshot_url=url)


async def thread_record(
    db: AsyncSession, owner: UUID, thread: str, *, create: bool = False, lock: bool = False
) -> dict[str, Any]:
    await set_tenant(db, owner)
    args = {"owner": owner, "thread": thread, "region": get_settings().DURABLE_REGION}
    if create or lock:
        # Account erasure takes the exclusive row lock before sealing its Threads.
        active = await db.scalar(text("""
            SELECT id FROM users WHERE id=:owner AND deactivated_at IS NULL AND purged_at IS NULL FOR SHARE
        """), args)
        if active is None:
            raise Refusal(401, "authentication_failed", "Active account required")
    if create:
        await db.execute(text("""
            INSERT INTO agent_threads (tenant_id, thread_id, owner_id, product_code, home_region)
            VALUES (:owner, :thread, :owner, 'aidrobe', :region) ON CONFLICT DO NOTHING
        """), args)
    query = """
        SELECT thread_id, thread_generation, product_code, latest_seq_id, home_region, status, lease_epoch
        FROM agent_threads WHERE tenant_id=:owner AND owner_id=:owner AND thread_id=:thread AND product_code='aidrobe'
    """
    if lock:
        query += " FOR UPDATE"
    row = (await db.execute(text(query), args)).mappings().one_or_none()
    if row is None or row["status"] != "active":
        raise Refusal(404, "thread_unavailable", "Thread unavailable")
    return dict(row)


async def run_record(db: AsyncSession, owner: UUID, run: str, *, lock: bool = False) -> dict[str, Any]:
    await set_tenant(db, owner)
    query = """
        SELECT r.*,t.home_region,t.thread_generation FROM agent_runs r JOIN agent_threads t USING (tenant_id,thread_id)
        WHERE r.tenant_id=:owner AND t.owner_id=:owner AND r.principal_id=:owner
        AND t.product_code='aidrobe' AND t.status='active' AND r.run_id=:run
    """
    row = (await db.execute(text(query + (" FOR UPDATE OF r" if lock else "")), {"owner": owner, "run": run})
           ).mappings().one_or_none()
    if row is None:
        raise Refusal(404, "run_unavailable", "Run unavailable")
    return dict(row)


async def resolve_interrupts(
    db: AsyncSession, owner: UUID, thread: str, run_input: dict[str, Any]
) -> str | None:
    entries = run_input.get("resume", [])
    ids = [entry["interruptId"] for entry in entries]
    args = {"owner": owner, "thread": thread, "new_run": run_input["runId"]}
    # The Thread lock already serializes admission. Lock every sibling including
    # previously answered rows so partial/stale bundles can never claim a subset.
    rows = (await db.execute(text("""
        SELECT interrupt_id, run_id, response_schema, status, expires_at > now() AS valid
        FROM agent_interrupts WHERE tenant_id=:owner AND thread_id=:thread AND user_id=:owner AND run_id=(
          SELECT run_id FROM agent_runs WHERE tenant_id=:owner AND thread_id=:thread
          AND principal_id=:owner AND status='interrupted' ORDER BY end_seq_id DESC NULLS LAST LIMIT 1
        ) ORDER BY interrupt_id FOR UPDATE
    """), args)).mappings().all()
    if not entries:
        if any(row["status"] == "pending" for row in rows):
            raise Refusal(409, "incomplete_resume", "Answer or abandon the pending interrupts before continuing")
        return None
    if not rows or len(ids) != len(set(ids)) or set(ids) != {row["interrupt_id"] for row in rows}:
        raise Refusal(409, "incomplete_resume", "Resume must answer every interrupt from one Run exactly once")
    previous = str(rows[0]["run_id"])
    if previous == run_input["runId"]:
        raise Refusal(409, "new_run_required", "Resume requires a new Run ID")
    by_id = {row["interrupt_id"]: row for row in rows}
    for entry in entries:
        row = by_id[entry["interruptId"]]
        if row["status"] != "pending" or (entry["status"] == "resolved" and not row["valid"]):
            raise Refusal(409, "interrupt_unavailable", "Interrupt already resolved or expired")
        if entry["status"] == "resolved" and not Draft202012Validator(
            row["response_schema"], format_checker=Draft202012Validator.FORMAT_CHECKER
        ).is_valid(entry.get("payload")):
            raise Refusal(422, "invalid_resolution", "Resolution payload violates the stored response schema")
        await db.execute(text("""
            UPDATE agent_interrupts SET status=:status, resolved_at=now(), resolved_by=:owner,
            resolution_payload=CAST(:payload AS jsonb), resume_run_id=:new_run
            WHERE tenant_id=:owner AND thread_id=:thread AND user_id=:owner AND interrupt_id=:id
        """), {**args, "id": entry["interruptId"], "status": entry["status"],
               "payload": json_text(entry.get("payload"))})
    return previous


def _tool_receipt(message: dict[str, Any], schema: dict[str, Any]) -> tuple[str, str]:
    content = message["content"]
    if "error" in message:
        # A declined or failed device action still answers the call. Never feed
        # error text back to a provider or treat it as a successful device result.
        return fingerprint({"error": message["error"], "content": content}), "failed"
    if isinstance(content, list):
        content = "".join(part["text"] for part in content if part["type"] == "text")
    try:
        result = json.loads(content)
        if not Draft202012Validator(schema).is_valid(result):
            raise ValueError
        return fingerprint(result), "declined" if result.get("acknowledged") is False else "completed"
    except (TypeError, ValueError, RecursionError) as exc:
        raise Refusal(422, "invalid_tool_result", "Result violates the registered schema") from exc


async def accept_tool_receipts(
    db: AsyncSession, owner: UUID, thread: str, run_input: dict[str, Any],
) -> list[dict[str, str]]:
    tools = {tool["name"]: tool for tool in frontend_catalog()}
    messages = run_input["messages"]
    receipts = [message for message in messages if message["role"] == "tool"]
    ids = [message["toolCallId"] for message in receipts]
    supplied = set(ids)
    if len(ids) != len(supplied):
        raise Refusal(422, "duplicate_tool_receipt", "Tool call appears twice in messages")
    args = {"owner": owner, "thread": thread, "run": run_input["runId"]}
    # Admission holds the Thread row lock, also taken by the publisher before
    # exposing pending calls. The complete bundle is resolved in one transaction.
    rows = (await db.execute(text("""
        SELECT tool_call_id, run_id, tool_name, consumed_by, result_digest FROM agent_frontend_calls
        WHERE tenant_id=:owner AND thread_id=:thread
        AND (consumed_by IS NULL OR tool_call_id = ANY(CAST(:ids AS text[])))
    """), {**args, "ids": ids})).mappings().all()
    calls = {row["tool_call_id"]: row for row in rows}
    if any(row["consumed_by"] is None and row["tool_call_id"] not in supplied for row in rows):
        raise Refusal(409, "incomplete_tool_results", "Answer every pending frontend call before continuing")
    accepted: list[dict[str, str]] = []
    for message in receipts:
        call = message["toolCallId"]
        row = calls.get(call)
        if row is None or row["tool_name"] not in tools:
            raise Refusal(409, "unknown_tool_call", "No matching server-issued frontend tool call")
        digest, status = _tool_receipt(message, tools[row["tool_name"]]["result_schema"])
        if row["consumed_by"] is not None:
            if row["result_digest"] != digest:
                raise Refusal(409, "tool_result_consumed", "Tool result already consumed")
            continue
        receipt = {"previous_run_id": row["run_id"], "tool_call_id": call}
        if status != "completed":
            receipt["status"] = status
        accepted.append(receipt)
        await db.execute(text("""
            UPDATE agent_frontend_calls SET consumed_by=:run, result_digest=:digest
            WHERE tenant_id=:owner AND thread_id=:thread AND tool_call_id=:call
        """), {**args, "call": call, "digest": digest})
    if not run_input.get("resume"):
        if messages and messages[-1]["role"] == "tool":
            if not accepted:
                raise Refusal(409, "tool_result_consumed", "Tool result already consumed")
        else:
            try:
                _, materials = ask_turn_from_input(run_input)
            except DomainRejected as exc:
                raise Refusal(
                    422, "unsupported_message",
                    "Aidrobe Ask requires user text and supported, bounded reference materials",
                ) from exc
            if materials and not get_settings().ENABLE_DURABLE_ASK_TEXT_MATERIALS:
                raise Refusal(422, "material_capability_unavailable", "Reference materials are unavailable")
            if has_reference_image(materials) and not image_materials_available(get_settings()):
                raise Refusal(422, "material_capability_unavailable", "Image reference analysis is unavailable")
            if len(reference_images(materials)) > 1 and not multi_image_materials_available(get_settings()):
                raise Refusal(422, "material_capability_unavailable", "Multiple image references are unavailable")
            try:
                command = read_material_scope(run_input, materials)
            except MaterialInputError as exc:
                raise Refusal(422, "invalid_material_scope", "Invalid reference material action") from exc
            if command is not None:
                settings = get_settings()
                if not (settings.ENABLE_DURABLE_ASK_MATERIAL_SCOPE and settings.ENABLE_DURABLE_ASK_TEXT_MATERIALS):
                    raise Refusal(422, "material_capability_unavailable", "Conversation references unavailable")
                pointer = await source_pointer(db, owner, thread)
                if command.expected_source != (pointer[0] if pointer else None):
                    raise Refusal(
                        409, "material_scope_conflict", "Reference materials changed; refresh the conversation",
                    )
                if command.mode == "reuse":
                    assert command.expected_source is not None
                    try:
                        await load_retained_materials(db, owner, thread, command.expected_source)
                    except MaterialInputError as exc:
                        raise Refusal(409, "material_scope_unavailable", "Retained materials unavailable") from exc

    return accepted


async def enqueue(db: AsyncSession, owner: UUID, thread: str, run: str, kind: str,
                  epoch: int = 0, mode: str = "ask") -> None:
    await db.execute(text("""
        INSERT INTO agent_command_outbox (command_id,tenant_id,thread_id,run_id,command_type,payload)
        VALUES (gen_random_uuid(),:owner,:thread,:run,:kind,CAST(:payload AS jsonb)) ON CONFLICT DO NOTHING
    """), {"owner": owner, "thread": thread, "run": run, "kind": kind,
           "payload": json_text({"epoch": epoch, "mode": mode})})


def acceptance(thread: str, run: str, seq: int) -> dict[str, Any]:
    base = f"/platform/v1/threads/{path_id(thread)}"
    return {"thread_id": thread, "run_id": run, "status": "accepted", "accepted_seq_id": str(seq),
            "protocol_version": "1.0", "delivery_profile": "durable/1",
            "events_url": base + "/events", "snapshot_url": base + "/snapshot"}


async def insert_run(
    db: AsyncSession, owner: UUID, run_input: dict[str, Any], key: str, digest: str,
    conditions: list[dict[str, Any]],
) -> None:
    thread, run = run_input["threadId"], run_input["runId"]
    inserted = await db.scalar(text("""
        INSERT INTO agent_runs (tenant_id,run_id,thread_id,principal_id,parent_run_id,idempotency_key,
            request_fingerprint,workflow_id,status,run_input,domain_preconditions)
        VALUES (:owner,:run,:thread,:owner,:parent,:key,:digest,:workflow,'accepted',
            CAST(:input AS jsonb),CAST(:conditions AS jsonb)) ON CONFLICT DO NOTHING RETURNING run_id
    """), {"owner": owner, "thread": thread, "run": run, "key": key, "digest": digest,
           "workflow": "aidrobe-run-" + fingerprint([str(owner), run, new_id()]), "input": json_text(run_input),
           "conditions": json_text(conditions), "parent": run_input.get("parentRunId")})
    if inserted is None:
        raise Refusal(409, "run_id_conflict", "Run ID is already in use")


async def start_run(
    db: AsyncSession, owner: UUID, thread: str, run: str, epoch: int, mode: str, batch: list[PendingEvent],
    previous: str | None = None,
) -> int:
    seq = (await append_batch(db, owner, thread, batch, expected_epoch=epoch))[0]
    await db.execute(text("""
        UPDATE agent_runs SET start_seq_id=:seq, resumed_from_run_id=:previous
        WHERE tenant_id=:owner AND thread_id=:thread AND run_id=:run
    """), {"owner": owner, "thread": thread, "run": run, "seq": seq, "previous": previous})
    await enqueue(db, owner, thread, run, "start", epoch, mode)
    return seq


async def admit(
    db: AsyncSession, owner: UUID, thread: str, run_input: dict[str, Any], conditions: list[dict[str, Any]],
    key: str, *, register_thread: bool = False, enabled: bool = True, watch: dict[str, Any] | None = None,
    thread_generation: str | None = None, if_match_revision: int | None = None,
    runtime_enabled: bool = True,
) -> dict[str, Any]:
    run = str(run_input["runId"])
    if thread != run_input["threadId"]:
        raise Refusal(422, "thread_mismatch", "Thread IDs must match")
    if not key.isascii() or not key.isprintable() or not 1 <= len(key.strip()) <= 160 or len(key) > 160:
        raise Refusal(422, "invalid_idempotency_key", "A stable printable key of 1–160 characters is required")
    t = await thread_record(db, owner, thread, create=register_thread, lock=True)
    require_generation(t, thread_generation)
    require_home(t["home_region"])
    args = {"owner": owner, "thread": thread, "key": key, "run": run}
    if watch is not None and (if_match_revision is not None or conditions or run_input.get("resume")
                              or run_input["messages"] or run_input.get("tools")):
        raise Refusal(422, "invalid_observation", "Resource observation requires empty messages and no preconditions")
    old = (await db.execute(text("""
        SELECT run_id, request_fingerprint, start_seq_id, domain_preconditions FROM agent_runs
        WHERE tenant_id=:owner AND thread_id=:thread AND principal_id=:owner AND idempotency_key=:key
    """), args)).mappings().one_or_none()
    if if_match_revision is not None:
        if old is None:
            binding = (await db.execute(text("""
                SELECT c.id, c.styling_revision FROM agent_thread_domains d
                JOIN ask_conversations c ON c.id=d.conversation_id AND c.user_id=:owner
                WHERE d.tenant_id=:owner AND d.thread_id=:thread
            """), args)).one_or_none()
            if (binding is None or binding.styling_revision != if_match_revision
                    or (conditions and conditions[0]["aggregate_id"] != str(binding.id))):
                raise Refusal(412, "precondition_mismatch", "If-Match requires the bound conversation at this revision")
            aggregate_id = str(binding.id)
        else:
            # A prior acceptance survives later edits or deletion of its original domain binding.
            previous = old["domain_preconditions"]
            if len(previous) != 1 or previous[0]["aggregate_type"] != "ask_conversation":
                raise Refusal(409, "idempotency_conflict", "This key identifies a different request")
            aggregate_id = previous[0]["aggregate_id"]
        if not conditions:
            conditions = [{"aggregate_type": "ask_conversation", "aggregate_id": aggregate_id,
                           "expected_revision": if_match_revision}]
    if old is not None and conditions == old["domain_preconditions"]:
        # Match the persisted spelling of an integral JSON number (e.g. 1.0 vs 1).
        conditions = old["domain_preconditions"]
    digest = fingerprint({"input": run_input, "domain_preconditions": conditions, "observe": watch})
    if old is not None:
        if old["request_fingerprint"] != digest:
            raise Refusal(409, "idempotency_conflict", "This key identifies a different request")
        return acceptance(thread, old["run_id"], old["start_seq_id"])
    # The rollout switch is evaluated only for new admissions. A lost 202
    # response must still be recoverable after the operator closes admission.
    if not runtime_enabled:
        raise Refusal(503, "adapter_disabled", "Durable execution is not enabled")
    if not enabled and watch is None:
        raise Refusal(503, "adapter_disabled", "Aidrobe Ask is unavailable")
    props = run_input.get("forwardedProps")
    if isinstance(props, dict) and SCOPE_KEY in props and (
        watch is not None or run_input.get("resume") or not run_input["messages"]
        or run_input["messages"][-1]["role"] != "user"
    ):
        raise Refusal(422, "invalid_material_scope", "Reference commands require a new user Ask")
    parent = run_input.get("parentRunId")
    if parent is not None and (await run_record(db, owner, parent))["thread_id"] != thread:
        raise Refusal(409, "invalid_parent", "Parent Run belongs to another Thread")
    await insert_run(db, owner, run_input, key, digest, conditions)
    previous = None
    receipts = []
    stage = None
    if watch is None:
        previous = await resolve_interrupts(db, owner, thread, run_input)
        receipts = await accept_tool_receipts(db, owner, thread, run_input)
    else:
        stage = await attach_watch(db, owner, thread, run, watch)
    event = {"type": "RUN_STARTED", "threadId": thread, "runId": run, "protocolVersion": "1.0"}
    if parent is not None:
        event["parentRunId"] = parent
    batch = [PendingEvent(run, event)]
    if watch and stage is not None:
        batch.append(stage_event(run, watch["kind"], watch["resource_id"], stage))
    if receipts:
        batch.append(PendingEvent(run, {
            "type": "CUSTOM", "name": "durable.frontend_tool.resolved", "value": {"receipts": receipts},
        }))
    if previous is not None:
        batch.append(PendingEvent(run, {
            "type": "CUSTOM", "name": "durable.interrupt.resolved",
            "value": {"previous_run_id": previous, "resolutions": [
                {"interrupt_id": e["interruptId"], "status": e["status"]} for e in run_input["resume"]
            ]},
        }))
    seq = await start_run(db, owner, thread, run, t["lease_epoch"], "observe" if watch else "ask", batch, previous)
    return acceptance(thread, run, seq)


async def cancel(db: AsyncSession, owner: UUID, run: str, thread_generation: str | None = None) -> dict[str, Any]:
    row = await run_record(db, owner, run, lock=True)
    require_generation(row, thread_generation)
    require_home(row["home_region"])
    if row["status"] not in TERMINAL:
        await db.execute(text("""
            UPDATE agent_runs SET status='cancel_requested',updated_at=now() WHERE tenant_id=:owner AND run_id=:run
        """), {"owner": owner, "run": run})
        await enqueue(db, owner, row["thread_id"], run, "cancel")
        row["status"] = "cancel_requested"
    return row
