"""AG-UI and Durable HTTP entry points. The standalone contract lives under /contracts."""
import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry import trace
from sqlalchemy import text

from app.application.ask.material_scope import MATERIAL_LIFECYCLE_CAPABILITY, MATERIAL_SCOPE_CAPABILITY
from app.application.ask.materials import (
    DOCX_TEXT_CAPABILITY,
    IMAGE_MATERIAL_CAPABILITY,
    MULTI_IMAGE_CAPABILITY,
    PDF_OCR_CAPABILITY,
    PDF_TEXT_CAPABILITY,
    TEXT_MATERIAL_CAPABILITY,
    MaterialInputError,
    image_materials_available,
    multi_image_materials_available,
)
from app.application.durable.answer_delivery import CAPABILITY, READER_CAPABILITY, SPAN_BATCH_COUNT, is_answer_span
from app.application.durable.control import (
    CONTRACTS,
    Refusal,
    check_id,
    cursor,
    from_path,
    json_text,
    new_id,
    run_request,
    validate_body,
)
from app.application.durable.execution_policy import choose_ask_execution_policy
from app.application.durable.protocol import (
    DURABLE_PROTO,
    SCHEMA_DIGEST,
    SSE,
    STANDARD_PROTO,
    encode_durable,
    encode_standard,
    negotiate_standard,
)
from app.application.durable.tools import aidrobe_catalog
from app.common.exceptions import FriendlyException
from app.config.settings import get_settings
from app.infrastructure.cache.client import get_redis_client
from app.infrastructure.durable import control, delivery, ledger
from app.infrastructure.durable.answer_delivery import render_answer_events, render_snapshot_messages
from app.infrastructure.durable.archive_replay import read_archived_page
from app.infrastructure.durable.material_scope import (
    load_retained_materials,
    material_history,
    revoke_material_input,
    source_pointer,
)
from app.infrastructure.persistence.session import AsyncSessionLocal
from app.presentation.api.v1.deps import get_current_user

router = APIRouter(include_in_schema=False)
tracer = trace.get_tracer(__name__)
_MAX_BODY = 256 * 1024
ASK_HISTORY_BINDING_CAPABILITY = "aidrobe.ask_history_binding/1"


async def principal(request: Request) -> UUID:
    # End identity lookup before entering an SSE generator.
    async with AsyncSessionLocal.begin() as db:
        try:
            user = await get_current_user(
                db, get_settings(), request.headers.get("authorization"), request.headers.get("x-user-id")
            )
        except FriendlyException as exc:
            raise Refusal(exc.status_code, "authentication_failed", exc.message) from exc
        return user.id


Owner = Annotated[UUID, Depends(principal)]


def strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate JSON key")
    return result


def validate_strings(value: Any) -> None:
    if isinstance(value, str):
        if chr(0) in value:
            raise ValueError("NUL is not valid in PostgreSQL text")
    elif isinstance(value, dict):
        for key, entry in value.items():
            validate_strings(key)
            validate_strings(entry)
    elif isinstance(value, list):
        for entry in value:
            validate_strings(entry)


async def body(request: Request, schema: str | None = None) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise Refusal(415, "unsupported_media_type", "Expected application/json")
    raw = bytearray()
    async for piece in request.stream():
        if len(raw) + len(piece) > _MAX_BODY:
            raise Refusal(413, "input_too_large", "Run input exceeds 256 KiB")
        raw.extend(piece)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        # PostgreSQL jsonb rejects escaped NUL and invalid Unicode scalars.
        json_text(data).encode()
        validate_strings(data)
        if not isinstance(data, dict):
            raise ValueError
        return validate_body(schema, data) if schema else data
    except (ValueError, RecursionError) as exc:
        raise Refusal(422, "invalid_json", "Expected a valid UTF-8 JSON object") from exc


def thread_view(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("thread_id", "product_code", "home_region", "status")} | {
        "thread_generation": str(row["thread_generation"]),
        "latest_seq_id": str(row["latest_seq_id"])
    }


def run_view(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("thread_id", "run_id", "status", "outcome_code")} | {
        "start_seq_id": str(row["start_seq_id"]),
        "end_seq_id": None if row["end_seq_id"] is None else str(row["end_seq_id"]),
    }


@router.post("/platform/v1/threads", status_code=201)
async def create_thread(request: Request, owner: Owner) -> dict[str, Any]:
    data = await body(request, "ThreadCreate")
    thread = check_id(data["thread_id"]) if "thread_id" in data else new_id()
    async with AsyncSessionLocal.begin() as db:
        return thread_view(await control.thread_record(db, owner, thread, create=True))


@router.get("/platform/v1/threads/{thread_id}")
async def get_thread(thread_id: str, owner: Owner) -> dict[str, Any]:
    async with AsyncSessionLocal.begin() as db:
        return thread_view(await control.thread_record(db, owner, from_path(thread_id)))


@router.post("/platform/v1/threads/{thread_id}/runs", status_code=202)
async def create_run(thread_id: str, request: Request, owner: Owner) -> dict[str, Any]:
    payload = await body(request, "DurableRunRequest")
    run_input, conditions, revision = run_request(payload, request.headers.getlist("if-match"))
    with tracer.start_as_current_span("durable.run.admit"):
        async with AsyncSessionLocal.begin() as db:
            return await control.admit(
                db, owner, from_path(thread_id), run_input, conditions,
                request.headers.get("idempotency-key", ""), enabled=ask_available(),
                watch=payload.get("execution", {}).get("observe"), if_match_revision=revision,
                thread_generation=request.headers.get("x-durable-thread-generation"),
                runtime_enabled=runtime_admission_enabled(),
            )


def durable_media(accept: str | None) -> str:
    if not accept:
        return SSE
    supported = {}
    for item in accept.lower().split(","):
        mime, *parts = item.strip().split(";")
        quality = 1.0
        for part in parts:
            key, _, value = part.strip().partition("=")
            if key == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        supported[mime.strip()] = quality if 0 <= quality <= 1 else 0
    offers = [(supported.get(m, supported.get(m.split("/")[0] + "/*", supported.get("*/*", 0))), m)
              for m in (SSE, DURABLE_PROTO)]
    quality, media = max(offers, key=lambda pair: pair[0])
    if quality == 0:
        raise Refusal(406, "unsupported_binding", "Specify Durable Protobuf or text/event-stream")
    return media


def replay_frame(event: ledger.LedgerEvent, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if is_answer_span(event.payload) and (payload is None or payload.get("type") != "TEXT_MESSAGE_CONTENT"):
        raise ledger.LedgerIntegrityError("canonical answer reference must be resolved before replay")
    data = {"envelope_version": 1, "thread_id": event.thread_id, "run_id": event.run_id,
            "seq_id": str(event.seq_id), "occurred_at_unix_ms": int(event.created_at.timestamp() * 1000),
            "schema_digest": SCHEMA_DIGEST, "event": event.payload if payload is None else payload}
    if event.domain_commit_id:
        data["domain_commit_id"] = str(event.domain_commit_id)
    return data


async def stream(
    request: Request, owner: UUID, thread: str, after: int, media: str, generation: UUID,
    only_run: str | None = None,
) -> AsyncIterator[bytes]:
    refresh = time.monotonic() + 10
    source = delivery.subscribe(AsyncSessionLocal, get_redis_client(), owner, thread, after,
                                thread_generation=generation)
    next_event = asyncio.ensure_future(anext(source))
    try:
        while True:
            ready, _ = await asyncio.wait({next_event}, timeout=10)
            if time.monotonic() >= refresh:
                # Revocation/expiry closes the feed. A fresh connection reauthenticates.
                if await principal(request) != owner:
                    return
                refresh = time.monotonic() + 10
            if not ready:
                if media == SSE:
                    yield b": keep-alive\\n\\n"
                continue

            first = next_event.result()
            next_event = asyncio.ensure_future(anext(source))
            if only_run is not None and first.run_id != only_run:
                continue
            if not is_answer_span(first.payload):
                # Preserve immediate delivery for ordinary activity/status frames.
                if only_run is not None:
                    yield encode_standard(first.payload, media)
                    if first.payload["type"] in {"RUN_FINISHED", "RUN_ERROR"}:
                        return
                else:
                    yield encode_durable(first.payload, thread_id=thread, run_id=first.run_id,
                                         seq_id=first.seq_id,
                                         occurred_at_unix_ms=int(first.created_at.timestamp() * 1000),
                                         media_type=media,
                                         domain_commit_id=str(first.domain_commit_id)
                                         if first.domain_commit_id else None)
                continue

            # Coalesce only canonical answer spans. Flush after 50ms of quiet
            # or 8 frames, whichever comes first; other event types stay immediate.
            batch = [first]
            deadline = time.monotonic() + 0.05
            source_done = False
            while len(batch) < SPAN_BATCH_COUNT:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready, _ = await asyncio.wait({next_event}, timeout=remaining)
                if not ready:
                    break
                try:
                    batch.append(next_event.result())
                except StopAsyncIteration:
                    source_done = True
                    break
                next_event = asyncio.ensure_future(anext(source))

            selected = [event for event in batch if only_run is None or event.run_id == only_run]
            if selected:
                if any(is_answer_span(event.payload) for event in selected):
                    # One short authority transaction per bounded batch/source;
                    # never hold it across a slow socket.
                    async with AsyncSessionLocal.begin() as db:
                        payloads = await render_answer_events(db, owner, thread, generation, selected)
                else:
                    payloads = [event.payload for event in selected]

                for event, payload in zip(selected, payloads, strict=True):
                    if only_run is not None:
                        yield encode_standard(payload, media)
                        if payload["type"] in {"RUN_FINISHED", "RUN_ERROR"}:
                            return
                    else:
                        yield encode_durable(payload, thread_id=thread, run_id=event.run_id, seq_id=event.seq_id,
                                             occurred_at_unix_ms=int(event.created_at.timestamp() * 1000),
                                             media_type=media,
                                             domain_commit_id=str(event.domain_commit_id)
                                             if event.domain_commit_id else None)
            if source_done:
                return
    except (StopAsyncIteration, Refusal, ledger.ExpiredCursor, ledger.ThreadUnavailable, ledger.LedgerIntegrityError):
        # HTTP status is final. Replay or snapshot can diagnose a repeatedly truncated feed.
        return
    finally:
        next_event.cancel()
        await asyncio.gather(next_event, return_exceptions=True)
        await source.aclose()


def response(request: Request, owner: UUID, thread: str, after: int, media: str, generation: UUID,
             run: str | None = None
             ) -> StreamingResponse:
    headers = {"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no", "Vary": "Accept",
               "Content-Type": media}
    if run is None:
        headers.update({"X-AGUI-Delivery-Profile": "durable/1", "X-AGUI-Schema-Digest": SCHEMA_DIGEST,
                        "X-Durable-Thread-Generation": str(generation)})
    return StreamingResponse(stream(request, owner, thread, after, media, generation, run), headers=headers)


@router.post("/agui/v1/agent")
async def standard_agent(request: Request, owner: Owner) -> StreamingResponse:
    run_input, conditions, _ = run_request({"input": await body(request)})
    thread, run = run_input["threadId"], run_input["runId"]
    media = negotiate_standard(request.headers.get("accept"))
    async with AsyncSessionLocal.begin() as db:
        accepted = await control.admit(db, owner, thread, run_input, conditions,
                                       new_id(), register_thread=True, enabled=ask_available(),
                                       runtime_enabled=runtime_admission_enabled())
        row = await control.thread_record(db, owner, thread)
    return response(request, owner, thread, int(accepted["accepted_seq_id"]) - 1, media, row["thread_generation"], run)


@router.get("/platform/v1/threads/{thread_id}/events")
async def events(thread_id: str, request: Request, owner: Owner) -> StreamingResponse:
    thread = from_path(thread_id)
    if request.headers.get("x-agui-delivery-profile", "durable/1") != "durable/1":
        raise Refusal(406, "unsupported_profile", "Supported profile is durable/1")
    media = durable_media(request.headers.get("accept"))
    query, last = request.query_params.get("after_seq"), request.headers.get("last-event-id")
    if last is not None and query is not None and last != query:
        raise Refusal(409, "cursor_mismatch", "Use the same last-applied cursor in both locations")
    after = cursor(query if query is not None else last if last is not None else "0")
    async with AsyncSessionLocal.begin() as db:
        row = await control.thread_record(db, owner, thread)
        control.require_generation(row, request.headers.get("x-durable-thread-generation"))
        await ledger.check_cursor(db, owner, thread, after)
    return response(request, owner, thread, after, media, row["thread_generation"])


@router.get("/platform/v1/threads/{thread_id}/snapshot")
async def snapshot(thread_id: str, owner: Owner) -> dict[str, Any]:
    thread = from_path(thread_id)
    async with AsyncSessionLocal.begin() as db:
        row = await control.thread_record(db, owner, thread, lock=True)
        snap = await ledger.materialize_snapshot(db, owner, thread)
        messages = await render_snapshot_messages(
            db, owner, thread, row["thread_generation"], snap["messages_projection"],
        )
    return {"thread_id": thread, "thread_generation": str(row["thread_generation"]),
            "through_seq_id": str(snap["through_seq_id"]),
            "state_projection": snap["state_projection"], "messages_projection": messages,
            "runtime_projection": snap["recovery_projection"]}


@router.post("/platform/v1/threads/{thread_id}/replay")
async def replay(thread_id: str, request: Request, owner: Owner) -> dict[str, Any]:
    data = await body(request, "ReplayRequest")
    thread = from_path(thread_id)
    after = cursor(data.get("after_seq", "0"))
    limit = data.get("limit", 128)
    archived = False
    frames: list[dict[str, Any]] = []
    async with AsyncSessionLocal.begin() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        row = await control.thread_record(db, owner, thread)
        generation = row["thread_generation"]
        control.require_generation(row, request.headers.get("x-durable-thread-generation"))
        high = int(row["latest_seq_id"])
        end = cursor(data["through_seq"]) if "through_seq" in data else high
        if not after <= end <= high:
            raise Refusal(409, "invalid_replay_range", "Replay range exceeds the committed interval")
        try:
            page = await ledger.read_page(db, owner, thread, after, through_seq=end, limit=limit,
                                          thread_generation=generation)
            payloads = await render_answer_events(db, owner, thread, generation, page)
            frames = [replay_frame(event, payload) for event, payload in zip(page, payloads, strict=True)]
        except ledger.ExpiredCursor:
            if not data.get("allow_archive"):
                raise
            archived = True
    if archived:
        page = await read_archived_page(AsyncSessionLocal, owner, thread, after, end, limit,
                                        thread_generation=generation)
        if await principal(request) != owner:
            raise Refusal(401, "authentication_failed", "Identity changed during archive replay")
        async with AsyncSessionLocal.begin() as db:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            current = await control.thread_record(db, owner, thread)
            if current["thread_generation"] != generation:
                raise ledger.ExpiredCursor("Thread replaced during archive replay")
            payloads = await render_answer_events(db, owner, thread, generation, page)
            frames = [replay_frame(event, payload) for event, payload in zip(page, payloads, strict=True)]
    last = page[-1].seq_id if page else after
    return {"thread_generation": str(generation), "through_seq": str(end), "next_after_seq": str(last),
            "has_more": last < end,
            "events": frames}


@router.get("/platform/v1/runs/{run_id}")
async def get_run(run_id: str, owner: Owner) -> dict[str, Any]:
    async with AsyncSessionLocal.begin() as db:
        return run_view(await control.run_record(db, owner, from_path(run_id)))


@router.post("/platform/v1/runs/{run_id}/cancel", status_code=202)
async def cancel_run(run_id: str, request: Request, owner: Owner) -> dict[str, Any]:
    async with AsyncSessionLocal.begin() as db:
        return run_view(await control.cancel(db, owner, from_path(run_id),
                                             request.headers.get("x-durable-thread-generation")))


@router.get("/platform/v1/runs/{run_id}/checkpoints")
async def checkpoints(run_id: str, owner: Owner) -> dict[str, Any]:
    run = from_path(run_id)
    async with AsyncSessionLocal.begin() as db:
        await control.run_record(db, owner, run)
        rows = (await db.execute(text("""
            SELECT checkpoint_id::text,through_seq_id::text,schema_version,created_at
            FROM agent_checkpoints WHERE tenant_id=:owner AND run_id=:run ORDER BY through_seq_id,created_at
        """), {"owner": owner, "run": run})).mappings().all()
    return {"checkpoints": [dict(row) for row in rows]}


@router.get("/platform/v1/interrupts/{interrupt_id}")
async def get_interrupt(interrupt_id: str, owner: Owner) -> dict[str, Any]:
    async with AsyncSessionLocal.begin() as db:
        await ledger.set_tenant(db, owner)
        row = (await db.execute(text("""
            SELECT i.thread_id,i.run_id,i.interrupt_id,i.reason,i.response_schema,i.status,i.expires_at
            FROM agent_interrupts i JOIN agent_threads t USING (tenant_id,thread_id)
            WHERE i.tenant_id=:owner AND i.user_id=:owner AND t.owner_id=:owner
            AND t.product_code='aidrobe' AND t.status='active' AND i.interrupt_id=:interrupt
        """), {"owner": owner, "interrupt": from_path(interrupt_id)})).mappings().one_or_none()
        if row is None:
            raise Refusal(404, "interrupt_unavailable", "Interrupt unavailable")
        return dict(row)


def runtime_admission_enabled() -> bool:
    settings = get_settings()
    return settings.APP_ENV != "prod" or settings.ENABLE_DURABLE_RUNTIME


def ask_available() -> bool:
    settings = get_settings()
    if not runtime_admission_enabled() or not settings.ENABLE_ASK_AIDROBE or settings.LLM_PROVIDER == "none":
        return False
    # Production capability discovery must also have a configured usable
    # provider route. This is configuration validation, not a health probe.
    return settings.APP_ENV != "prod" or choose_ask_execution_policy("", [], settings) is not None


@router.get("/platform/v1/tools")
async def tools(owner: Owner) -> dict[str, Any]:
    return {"tools": aidrobe_catalog().entries() if ask_available() else []}


@router.get("/platform/v1/aidrobe/conversations/{conversation_id}/binding")
async def ask_history_binding(conversation_id: UUID, owner: Owner) -> dict[str, Any]:
    """Product extension: find the exact Run of the latest saved Ask answer.

    Never infer a Thread ID from a business UUID or an arbitrary historical
    Run. Legacy / unbound / ambiguous answers are intentionally unavailable.
    """
    async with AsyncSessionLocal.begin() as db:
        await ledger.set_tenant(db, owner)
        rows = (await db.execute(text("""
            WITH latest AS (
                SELECT m.ask_session_id
                FROM ask_messages m JOIN ask_conversations c ON c.id=m.conversation_id
                WHERE m.conversation_id=:conversation AND m.user_id=:owner AND c.user_id=:owner
                  AND m.role='assistant'
                ORDER BY m.created_at DESC,m.ask_session_id DESC NULLS LAST,m.id DESC LIMIT 1
            )
            SELECT DISTINCT t.thread_id,t.thread_generation::text,r.run_id,s.id::text AS answer_id
            FROM latest l
            JOIN ask_sessions s ON s.id=l.ask_session_id AND s.user_id=:owner AND s.answer IS NOT NULL
            JOIN agent_thread_domains d ON d.conversation_id=:conversation AND d.tenant_id=:owner
            JOIN agent_threads t USING (tenant_id,thread_id)
            JOIN agent_domain_commits c USING (tenant_id,thread_id)
            JOIN agent_runs r ON (r.tenant_id,r.thread_id,r.run_id)=(c.tenant_id,c.thread_id,c.run_id)
            WHERE t.owner_id=:owner AND t.product_code='aidrobe' AND t.status='active'
              AND r.principal_id=:owner AND c.product_code='aidrobe' AND c.status='confirmed'
              AND c.domain_revisions @> jsonb_build_array(
                  jsonb_build_object('aggregate_type','ask_conversation','aggregate_id',CAST(:conversation AS text)),
                  jsonb_build_object('aggregate_type','ask_session','aggregate_id',s.id::text)
              )
            LIMIT 2
        """), {"owner": owner, "conversation": conversation_id})).mappings().all()
        if len(rows) != 1:
            raise Refusal(404, "ask_binding_unavailable", "No uniquely attributable saved Ask")
        return dict(rows[0])


@router.get("/platform/v1/aidrobe/threads/{thread_id}/materials")
async def retained_material_summary(thread_id: str, owner: Owner) -> dict[str, Any]:
    settings = get_settings()
    if not (settings.ENABLE_DURABLE_ASK_TEXT_MATERIALS and settings.ENABLE_DURABLE_ASK_MATERIAL_SCOPE):
        raise Refusal(404, "material_scope_unavailable", "Conversation references unavailable")
    thread = from_path(thread_id)
    async with AsyncSessionLocal.begin() as db:
        await control.thread_record(db, owner, thread)
        pointer = await source_pointer(db, owner, thread)
        if pointer is None:
            return {"source_run_id": None, "available": False, "count": 0}
        try:
            retained = await load_retained_materials(db, owner, thread, pointer[0])
        except MaterialInputError:
            # The exact source identity remains available for explicit clear
            # or replace; no source contents or false claim of availability.
            return {"source_run_id": pointer[0], "input_run_id": pointer[1], "available": False, "count": 0}
        return {**retained.public_summary(), "input_run_id": retained.input_run_id}


@router.get("/platform/v1/aidrobe/threads/{thread_id}/materials/history")
async def retained_material_history(
    thread_id: str, owner: Owner, before_run_id: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    if not (settings.ENABLE_DURABLE_ASK_TEXT_MATERIALS and settings.ENABLE_DURABLE_ASK_MATERIAL_SCOPE):
        raise Refusal(404, "material_scope_unavailable", "Conversation references unavailable")
    thread = from_path(thread_id)
    before = check_id(before_run_id) if before_run_id is not None else None
    async with AsyncSessionLocal.begin() as db:
        row = await control.thread_record(db, owner, thread)
        control.require_home(row["home_region"])
        return await material_history(db, owner, thread, before=before)


@router.post("/platform/v1/aidrobe/threads/{thread_id}/materials/revoke")
async def revoke_retained_material(thread_id: str, request: Request, owner: Owner) -> dict[str, Any]:
    settings = get_settings()
    if not (settings.ENABLE_DURABLE_ASK_TEXT_MATERIALS and settings.ENABLE_DURABLE_ASK_MATERIAL_SCOPE):
        raise Refusal(404, "material_scope_unavailable", "Conversation references unavailable")
    thread = from_path(thread_id)
    data = await body(request)
    if set(data) != {"input_run_id"} or not isinstance(data["input_run_id"], str):
        raise Refusal(422, "invalid_request", "An exact original material input Run is required")
    source = check_id(data["input_run_id"])
    generation = request.headers.get("x-durable-thread-generation")
    if generation is None:
        raise Refusal(422, "invalid_request", "Thread generation required")
    async with AsyncSessionLocal.begin() as db:
        row = await control.thread_record(db, owner, thread, lock=True)
        control.require_generation(row, generation)
        control.require_home(row["home_region"])
        return await revoke_material_input(db, owner, thread, source)


@router.get("/platform/v1/products/{code}/capabilities")
async def capabilities(code: str, owner: Owner) -> dict[str, Any]:
    if code != "aidrobe":
        raise Refusal(404, "product_unavailable", "Product unavailable")
    return {"product_code": code, "protocol_version": "1.0", "delivery_profile": "durable/1",
            "schema_digest": SCHEMA_DIGEST, "bindings": [SSE, STANDARD_PROTO, DURABLE_PROTO],
            "capabilities": (["observe.import", "observe.tryon"] if runtime_admission_enabled() else []) + (
                # With admission open, the reader is independent of the
                # canonical stream-write flag. Closing production admission
                # withdraws client-facing Ask capabilities, not read routes.
                ["aidrobe.ask", "ui.focus_garment_slot", READER_CAPABILITY, ASK_HISTORY_BINDING_CAPABILITY] + (
                    [CAPABILITY] if get_settings().DURABLE_CANONICAL_ANSWER_STREAM_ENABLED else []
                ) + (
                    [TEXT_MATERIAL_CAPABILITY, PDF_TEXT_CAPABILITY, PDF_OCR_CAPABILITY, DOCX_TEXT_CAPABILITY]
                    if get_settings().ENABLE_DURABLE_ASK_TEXT_MATERIALS else []
                ) + (
                    [IMAGE_MATERIAL_CAPABILITY] if image_materials_available(get_settings()) else []
                ) + (
                    [MULTI_IMAGE_CAPABILITY] if multi_image_materials_available(get_settings()) else []
                ) + (
                    [MATERIAL_SCOPE_CAPABILITY, MATERIAL_LIFECYCLE_CAPABILITY]
                    if (get_settings().ENABLE_DURABLE_ASK_TEXT_MATERIALS
                        and get_settings().ENABLE_DURABLE_ASK_MATERIAL_SCOPE) else []
                ) if ask_available() else []
            )}


def install(app: FastAPI) -> None:
    app.include_router(router)
    app.mount("/contracts", StaticFiles(directory=CONTRACTS), name="protocol_contracts")

    @app.exception_handler(Refusal)
    async def refused(request: Request, exc: Refusal) -> JSONResponse:
        return JSONResponse({"code": exc.code, "message": exc.message, "data": exc.data}, status_code=exc.status)

    @app.exception_handler(ledger.ExpiredCursor)
    async def expired(request: Request, exc: ledger.ExpiredCursor) -> JSONResponse:
        thread = request.path_params["thread_id"]
        return JSONResponse({"code": "cursor_expired", "message": "Install the Thread snapshot and resume",
                             "data": {"snapshot_url": f"/platform/v1/threads/{thread}/snapshot"}}, status_code=410)

    @app.exception_handler(ledger.AheadCursor)
    async def ahead(request: Request, exc: ledger.AheadCursor) -> JSONResponse:
        return JSONResponse({"code": "cursor_ahead", "message": "Cursor exceeds committed history", "data": {}},
                            status_code=409)

    @app.exception_handler(ledger.SnapshotUnavailable)
    async def unavailable(request: Request, exc: ledger.SnapshotUnavailable) -> JSONResponse:
        return JSONResponse({"code": "snapshot_unavailable", "message": "Projection rebuild unavailable", "data": {}},
                            status_code=503)

    @app.exception_handler(ledger.LedgerIntegrityError)
    async def ledger_unavailable(request: Request, exc: ledger.LedgerIntegrityError) -> JSONResponse:
        return JSONResponse({"code": "ledger_unavailable", "message": "Event integrity check failed", "data": {}},
                            status_code=503)

    @app.exception_handler(ledger.ThreadUnavailable)
    async def missing(request: Request, exc: ledger.ThreadUnavailable) -> JSONResponse:
        return JSONResponse({"code": "thread_unavailable", "message": "Thread unavailable", "data": {}},
                            status_code=404)
