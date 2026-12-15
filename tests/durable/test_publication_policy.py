from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.protocol import SSE, encode_standard
from app.application.durable.publication import authorize_public_event, next_projection
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.ledger import PendingEvent, append
from app.infrastructure.persistence.models.user import User


def test_private_events_validate_for_standard_binding_and_fail_publication() -> None:
    for payload in (
        {"type": "RAW", "event": {"prompt": "private"}},
        {"type": "TEXT_MESSAGE_END", "messageId": "m", "rawEvent": {"debug": True}},
        {"type": "ACTIVITY_SNAPSHOT", "messageId": "m", "activityType": "agent.progress",
         "content": {"stage": "preparing", "provider": {"raw": True}}},
        {"type": "CUSTOM", "name": "unregistered", "value": {}},
        {"type": "RUN_STARTED", "threadId": "t", "runId": "r",
         "input": {"messages": [], "threadId": "t", "runId": "r"}},
        {"type": "TOOL_CALL_ARGS", "toolCallId": "c", "delta": '{"item_id":"unverified"}'},
    ):
        assert encode_standard(payload, SSE).startswith(b"data: ")
        with pytest.raises(ValueError):
            authorize_public_event(payload)


def test_public_design_scope_is_categorical_and_immutable() -> None:
    event = {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "r/activity/design_scope",
        "activityType": "aidrobe.ask_plan", "content": {
            "stage": "scope_committed", "mode": "local_adjustment", "target_slots": ["shoes"],
            "preserved_slots": ["top", "bottom"], "locked_slots": ["top"],
        },
    }
    assert encode_standard(event, SSE).startswith(b"data: ")
    authorize_public_event(event)
    for extra in (
        {"provider": "private"}, {"target_slots": ["private tool"]}, {"locked_slots": ["top", "top"]},
        {"mode": "secret"}, {"preserved_slots": [{"id": "private"}]}, {"stage": "invented"},
    ):
        invalid = {**event, "content": {**event["content"], **extra}}
        with pytest.raises(ValueError):
            authorize_public_event(invalid)
    with pytest.raises(ValueError):
        authorize_public_event({
            "type": "ACTIVITY_DELTA", "messageId": event["messageId"], "activityType": "aidrobe.ask_plan",
            "patch": [{"op": "add", "path": "/progress", "value": 100}],
        })


def test_outfit_limits_only_accepts_actual_weather_check_flag() -> None:
    event = {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "r/activity/outfit_limits",
        "activityType": "aidrobe.ask_evidence", "content": {"stage": "outfit_limits", "weather_checked": False},
    }
    authorize_public_event(event)
    for content in (
        {"stage": "outfit_limits", "weather_checked": True, "insulation": "verified"},
        {"stage": "outfit_limits", "weather_checked": "true"},
        {"stage": "outfit_limits", "temperature": 4},
    ):
        with pytest.raises(ValueError):
            authorize_public_event({**event, "content": content})


def test_public_ask_evidence_rejects_free_text_and_invalid_claims() -> None:
    event = {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "r/activity/wardrobe_search",
        "activityType": "aidrobe.ask_evidence",
        "content": {"stage": "wardrobe_search", "count": 4, "filters": ["category", "preference"]},
    }
    authorize_public_event(event)
    for content in (
        {**event["content"], "text": "private reasoning"},
        {**event["content"], "count": True},
        {**event["content"], "count": 21},
        {**event["content"], "filters": ["private"]},
        {**event["content"], "category": "private category"},
        {"stage": "candidate_rejected", "reason": "private error"},
        {"stage": "reply_checked", "count": 4, "criteria": ["weather"]},
        {"stage": "weather_read", "kind": "private location"},
    ):
        with pytest.raises(ValueError):
            authorize_public_event({**event, "content": content})
    authorize_public_event({**event, "content": {**event["content"], "category": "top"}})
    authorize_public_event({**event, "content": {
        "stage": "reply_checked", "count": 4, "criteria": ["wearable", "weather"],
    }})


def test_reference_image_observation_is_bounded_and_cannot_claim_unread_garments() -> None:
    event = {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "r/activity/image_observed",
        "activityType": "aidrobe.ask_evidence",
        "content": {"stage": "image_observed", "usable": True, "garment_count": 2,
                    "categories": ["outerwear", "bottom"], "palette": ["navy"], "styles": ["classic"]},
    }
    authorize_public_event(event)
    for extra in (
        {"usable": False}, {"garment_count": 1}, {"garment_count": True},
        {"palette": ["private"]}, {"styles": ["private"]}, {"text": "private"},
    ):
        with pytest.raises(ValueError):
            authorize_public_event({**event, "content": {**event["content"], **extra}})


def test_reference_comparison_requires_two_distinct_sources_and_exact_derived_facts() -> None:
    event = {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "r/activity/reference_comparison",
        "activityType": "aidrobe.ask_evidence",
        "content": {
            "stage": "reference_comparison",
            "sources": [
                {"number": 2, "usable": True, "garment_count": 2, "categories": ["outerwear", "bottom"],
                 "palette": ["navy", "beige"], "styles": ["classic"], "formality": "business"},
                {"number": 3, "usable": True, "garment_count": 2, "categories": ["top", "bottom"],
                 "palette": ["white", "navy"], "styles": ["casual"], "formality": "casual"},
            ],
            "shared_palette": ["navy"], "shared_styles": [], "formality_relation": "different",
        },
    }
    authorize_public_event(event)
    for extra in (
        {"shared_palette": ["red"]}, {"shared_styles": ["classic"]}, {"formality_relation": "same"},
        {"winner": 2}, {"raw_text": "private"},
    ):
        with pytest.raises(ValueError):
            authorize_public_event({**event, "content": {**event["content"], **extra}})
    for extra in ({"number": 2}, {"usable": False}, {"palette": ["private"]}, {"sha256": "private"}):
        bad = deepcopy(event)
        bad["content"]["sources"][1].update(extra)
        with pytest.raises(ValueError):
            authorize_public_event(bad)


def test_ocr_and_word_public_evidence_disclose_coverage_without_text() -> None:
    event = {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "r/activity/materials_prepared",
        "activityType": "aidrobe.ask_evidence",
        "content": {
            "stage": "materials_prepared", "count": 3, "pdf_text_count": 1,
            "pdf_partial_count": 1, "pdf_ocr_count": 1, "docx_text_count": 1, "image_count": 1,
        },
    }
    authorize_public_event(event)
    for extra in (
        {"pdf_ocr_count": 2}, {"pdf_ocr_count": False}, {"pdf_ocr_count": 0},
        {"docx_text_count": 2}, {"docx_text_count": True}, {"count": 2},
        {"ocr_pages": [2]}, {"docx_text": "private"}, {"filename": "private.docx"},
    ):
        with pytest.raises(ValueError):
            authorize_public_event({**event, "content": {**event["content"], **extra}})


def test_pdf_material_public_evidence_is_bounded_and_never_exposes_document_contents() -> None:
    event = {
        "type": "ACTIVITY_SNAPSHOT", "messageId": "r/activity/materials_prepared",
        "activityType": "aidrobe.ask_evidence",
        "content": {"stage": "materials_prepared", "count": 2, "pdf_text_count": 1, "pdf_partial_count": 1},
    }
    authorize_public_event(event)
    for extra in (
        {"pdf_text_count": 3}, {"pdf_partial_count": 2}, {"pdf_partial_count": True},
        {"document_text": "private"}, {"filename": "private.pdf"}, {"text_pages": [1]},
    ):
        with pytest.raises(ValueError):
            authorize_public_event({**event, "content": {**event["content"], **extra}})


def test_projection_delta_is_atomic_and_cannot_reopen_a_terminal_commit() -> None:
    state = {"aidrobe": {"item_ids": []}, "com.example.durable": {"projection_version": 1,
             "domain_commit": {"id": "commit", "status": "confirmed", "domain_revisions": []}}}
    original = deepcopy(state)
    for operations in (
        [{"op": "replace", "path": "/com.example.durable/domain_commit/status", "value": "pending_sync"}],
        [{"op": "add", "path": "/aidrobe/private", "value": "secret"}, {"op": "remove", "path": "/aidrobe/private"}],
        [{"op": "replace", "path": "/aidrobe/item_ids", "value": ["unexpected"]}],
        [{"op": "remove", "path": "/com.example.durable/domain_commit"}],
    ):
        with pytest.raises(ValueError):
            next_projection(state, {"type": "STATE_DELTA", "delta": operations})
        assert state == original
    restored = next_projection(state, {"type": "STATE_DELTA", "delta": [
        {"op": "remove", "path": "/aidrobe/item_ids"},
        {"op": "add", "path": "/aidrobe/item_ids", "value": []},
    ]})
    assert restored == state == original
    with pytest.raises(ValueError):
        next_projection(state, {"type": "STATE_DELTA", "delta": [{"op": "remove", "path": "/aidrobe/item_ids"}]})


async def test_publication_requires_matching_transactional_receipt(db_session: AsyncSession) -> None:
    db, tenant, commit = db_session, uuid4(), uuid4()
    db.add(User(id=tenant))
    await db.flush()
    await admit(db, tenant, "t", {"threadId": "t", "runId": "r", "messages": [
        {"id": "q", "role": "user", "content": "test"},
    ]}, [], "idempotent", register_thread=True)
    state = {"aidrobe": {"item_ids": []}, "com.example.durable": {"projection_version": 1,
             "domain_commit": {"id": str(commit), "status": "pending_sync", "domain_revisions": []}}}
    event = PendingEvent("r", {"type": "STATE_SNAPSHOT", "snapshot": state}, commit)
    with pytest.raises(ValueError, match="receipt"):
        await append(db, tenant, "t", event)
    args = {"tenant": tenant, "commit": commit}
    await db.execute(text("""
        INSERT INTO agent_domain_commits(tenant_id,thread_id,domain_commit_id,run_id,
                                         product_code,status,domain_revisions)
        VALUES (:tenant,'t',:commit,'r','aidrobe','pending_sync','[]')
    """), args)
    assert await append(db, tenant, "t", event) == 2
    confirm = PendingEvent("r", {"type": "STATE_DELTA", "delta": [
        {"op": "replace", "path": "/com.example.durable/domain_commit/status", "value": "confirmed"},
    ]}, commit)
    with pytest.raises(ValueError, match="receipt"):
        await append(db, tenant, "t", confirm)
    await db.execute(text("""
        UPDATE agent_domain_commits SET status='confirmed' WHERE tenant_id=:tenant AND domain_commit_id=:commit
    """), args)
    assert await append(db, tenant, "t", confirm) == 3
