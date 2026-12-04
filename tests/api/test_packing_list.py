"""Packing list (M16) API tests — flag gating, generate, get/list, patch, rules.

Self-built app with get_db_session overridden to the testcontainers session,
mirroring tests/api/test_outfit_plan.py. The router calls get_settings()
directly (lru-cached, bypasses the dep override), so the flag is monkeypatched
on the consuming module.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.design_types import StylingConstraints
from app.application.ask.styling import StylingService
from app.application.packing import generate as packing_generate
from app.config.settings import Settings
from app.infrastructure.persistence.models.packing_list import PackingList
from app.infrastructure.persistence.models.recommendation import (
    DailyRecommendation,
    Outfit,
    OutfitItem,
    WearHistory,
)
from app.infrastructure.persistence.models.user import User, UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.session import get_db_session
from app.presentation.api.v1.routers import packing_list
from app.presentation.middlewares.exception_handler import setup_exception_handlers


def _build_app(session: AsyncSession) -> FastAPI:
    app = FastAPI()
    setup_exception_handlers(app)

    async def _db() -> AsyncSession:
        return session

    app.dependency_overrides[get_db_session] = _db
    app.include_router(packing_list.router)
    return app


def _enable_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        packing_list,
        "get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_PACKING_LIST=True),
    )


async def _ensure_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    existing = await session.scalar(select(User).where(User.id == user_id))
    if existing is None:
        session.add(User(id=user_id))
        await session.flush()


async def _seed_item(
    session: AsyncSession,
    user_id: uuid.UUID,
    category: str,
    *,
    fit_status: str = "fits_well",
    status: str = "wearable",
) -> WardrobeItem:
    item = WardrobeItem(
        user_id=user_id,
        title=f"{category} item",
        category=category,
        color_main="black",
        status=status,
        fit_status=fit_status,
    )
    session.add(item)
    await session.flush()
    return item


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


async def test_flag_off_returns_503(db_session: AsyncSession) -> None:
    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(uuid.uuid4())},
            json={"destination": "Shanghai", "days": 2, "scenes": ["business"]},
        )
    assert resp.status_code == 503


async def test_generate_picks_wearable_items(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    top = await _seed_item(db_session, user_id, "top")
    bottom = await _seed_item(db_session, user_id, "bottom")
    shoes = await _seed_item(db_session, user_id, "shoes")

    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={
                "destination": "Shanghai",
                "days": 2,
                "scenes": ["dinner"],
                "weather_hint": "cool",
                "departure_date": "2026-07-01",
            },
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["packing_list_id"]
    assert body["status"] == "draft"
    assert body["days"] == 2
    assert body["scenes"] == ["dinner"]
    picked_ids = {item["item_id"] for item in body["items"]}
    assert picked_ids == {str(top.id), str(bottom.id), str(shoes.id)}
    # 2 days x 3 categories (top/bottom/shoes) = 6 selections
    assert len(body["items"]) == 6
    assert {item["day"] for item in body["items"]} == {1, 2}


async def test_generate_excludes_non_wearable(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    wearable_top = await _seed_item(db_session, user_id, "top")
    await _seed_item(db_session, user_id, "top", status="archived")

    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["dinner"]},
        )
    assert resp.status_code == 200, resp.text
    top_ids = {item["item_id"] for item in resp.json()["items"] if item["scene"] == "dinner"}
    assert str(wearable_top.id) in top_ids
    assert len(top_ids) >= 1


async def test_generate_skips_recently_worn(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    recent_top = await _seed_item(db_session, user_id, "top")
    fresh_top = await _seed_item(db_session, user_id, "top")

    # Build an outfit that wore `recent_top` 3 days before departure.
    departure = date(2026, 7, 10)
    daily = DailyRecommendation(
        user_id=user_id,
        recommendation_date=departure,
        status="ready",
        generation_source="manual",
    )
    db_session.add(daily)
    await db_session.flush()
    outfit = Outfit(
        daily_recommendation_id=daily.id,
        user_id=user_id,
        outfit_type="safe",
        title="Worn outfit",
        reason_text="x",
        score_total=0.5,
        rank_order=1,
        created_at=datetime.now(UTC),
    )
    db_session.add(outfit)
    await db_session.flush()
    db_session.add(
        OutfitItem(
            outfit_id=outfit.id,
            item_id=recent_top.id,
            role="top",
            display_order=1,
            created_at=datetime.now(UTC),
        )
    )
    db_session.add(
        WearHistory(
            user_id=user_id,
            outfit_id=outfit.id,
            worn_date=date(2026, 7, 7),
            selected_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
        )
    )
    await db_session.flush()

    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["dinner"], "departure_date": "2026-07-10"},
        )
    assert resp.status_code == 200, resp.text
    picked_ids = {item["item_id"] for item in resp.json()["items"]}
    assert str(recent_top.id) not in picked_ids
    assert str(fresh_top.id) in picked_ids


async def test_get_and_list(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    await _seed_item(db_session, user_id, "top")

    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["dinner"]},
        )
        pl_id = created.json()["packing_list_id"]

        detail = await client.get(
            f"/v1/packing-lists/{pl_id}", headers={"X-User-Id": str(user_id)}
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["packing_list_id"] == pl_id

        history = await client.get(
            "/v1/packing-lists", headers={"X-User-Id": str(user_id)}
        )
        assert history.status_code == 200, history.text
        assert any(pl["packing_list_id"] == pl_id for pl in history.json())


async def test_get_not_found_returns_404(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.get(
            f"/v1/packing-lists/{uuid.uuid4()}", headers={"X-User-Id": str(user_id)}
        )
    assert resp.status_code == 404


async def test_patch_replaces_items_and_confirms(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    top = await _seed_item(db_session, user_id, "top")
    replacement = await _seed_item(db_session, user_id, "top")

    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["dinner"]},
        )
        pl_id = created.json()["packing_list_id"]

        patched = await client.patch(
            f"/v1/packing-lists/{pl_id}",
            headers={"X-User-Id": str(user_id)},
            json={
                "items": [
                    {
                        "item_id": str(replacement.id),
                        "day": 1,
                        "scene": "dinner",
                        "notes": "swapped",
                    }
                ],
                "status": "confirmed",
            },
        )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["status"] == "confirmed"
    assert len(body["items"]) == 1
    assert body["items"][0]["item_id"] == str(replacement.id)
    assert str(top.id) not in {item["item_id"] for item in body["items"]}

    # persisted
    stored = await db_session.scalar(
        select(PackingList).where(PackingList.id == uuid.UUID(pl_id))
    )
    assert stored is not None
    assert stored.status == "confirmed"


async def test_patch_invalid_status_returns_422(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    await _seed_item(db_session, user_id, "top")
    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["dinner"]},
        )
        pl_id = created.json()["packing_list_id"]
        resp = await client.patch(
            f"/v1/packing-lists/{pl_id}",
            headers={"X-User-Id": str(user_id)},
            json={"status": "bogus"},
        )
    assert resp.status_code == 422


def _enable_planner(monkeypatch: pytest.MonkeyPatch, *, designer_sessions: bool = False) -> None:
    # Router gate (ENABLE_PACKING_LIST) + the use case's planner flag live in two
    # different modules' lru-cached get_settings; patch both.
    settings = Settings(
        APP_ENV="dev", ENABLE_PACKING_LIST=True, ENABLE_PACKING_PLANNER=True,
        ENABLE_DESIGNER_SESSIONS=designer_sessions,
    )
    monkeypatch.setattr(packing_list, "get_settings", lambda: settings)
    monkeypatch.setattr(packing_generate, "get_settings", lambda: settings)


async def test_departure_date_reaches_the_selection_and_persisted_checklist(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    winter = await _seed_item(db_session, user_id, "top")
    summer = await _seed_item(db_session, user_id, "top")
    winter.season_tags = {"tags": ["winter"]}
    summer.season_tags = {"tags": ["summer"]}
    await _seed_item(db_session, user_id, "bottom")
    await _seed_item(db_session, user_id, "shoes")
    await db_session.flush()
    headers = {"X-User-Id": str(user_id)}
    async with _client(_build_app(db_session)) as client:
        for departure, expected, other in (("2027-01-15", winter, summer), ("2027-07-15", summer, winter)):
            created = await client.post(
                "/v1/packing-lists", headers=headers,
                json={"scenes": ["leisure"], "days": 1, "departure_date": departure},
            )
            assert created.status_code == 200, created.text
            body = created.json()
            fetched = await client.get(f"/v1/packing-lists/{body['packing_list_id']}", headers=headers)
            assert fetched.status_code == 200, fetched.text
            persisted = fetched.json()
            daily_ids = set(persisted["plan"]["daily_outfits"][0]["item_ids"])
            assert str(expected.id) in daily_ids and str(other.id) not in daily_ids
            assert daily_ids == {item["item_id"] for item in persisted["items"]}


async def test_planner_returns_persisted_plan_with_daily_outfits_and_missing_items(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    # Top/bottom/shoes enough for outfits; light shoes + no outerwear → warnings.
    owned = {
        str((await _seed_item(db_session, user_id, "top")).id),
        str((await _seed_item(db_session, user_id, "bottom")).id),
    }
    shoes = await _seed_item(db_session, user_id, "shoes")
    shoes.color_main = "white"
    await db_session.flush()
    owned.add(str(shoes.id))

    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={
                "destination": "Tokyo",
                "days": 2,
                "scenes": ["business", "casual"],
                "weather_hint": "cold and rainy",
            },
        )
        assert created.status_code == 200
        body = created.json()
        plan = body["plan"]
        assert plan is not None
        # Per-day plan cycles the two occasions and references only owned items.
        assert [d["occasion"] for d in plan["daily_outfits"]] == ["business", "casual"]
        referenced = {iid for d in plan["daily_outfits"] for iid in d["item_ids"]}
        assert referenced and referenced <= owned
        # No user settings → product default zh-CN; copy is rendered in Chinese.
        assert plan["weather_summary"] == "偏冷，可能有雨"
        assert plan["summary"] == "2天Tokyo行李清单（商务，休闲）"
        assert all("天" in p["reason"] for p in plan["packing_items"])
        assert plan["daily_outfits"][0]["reasoning"][0] == "当天安排：商务"
        # business needs outerwear (absent) + rain/light-shoes → missing warnings.
        categories = {m["category"] for m in plan["missing_items"]}
        assert "outerwear" in categories
        assert "waterproof shoes" in categories
        assert plan["packing_items"]

        # Persisted: GET returns the same plan snapshot.
        pl_id = body["packing_list_id"]
        fetched = await client.get(
            f"/v1/packing-lists/{pl_id}", headers={"X-User-Id": str(user_id)}
        )
    assert fetched.status_code == 200
    assert fetched.json()["plan"]["summary"] == plan["summary"]


@pytest.mark.parametrize("max_items", [None, 3])
async def test_linked_trip_restores_the_actual_saved_selection(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, max_items: int | None,
) -> None:
    _enable_planner(monkeypatch, designer_sessions=True)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    top = await _seed_item(db_session, user_id, "top")
    bottom = await _seed_item(db_session, user_id, "bottom")
    shoes = await _seed_item(db_session, user_id, "shoes")
    spare_top = await _seed_item(db_session, user_id, "top")
    spare_top.title = "Spare knit"
    spare_top.name_source = "user"
    outfit_item_ids = [top.id, bottom.id, shoes.id]

    styling = StylingService(db_session, user_id)
    conversation = await styling.conversations.create_conversation(user_id=user_id)
    revision = await styling.save_draft(
        conversation_id=conversation.id, expected_revision=0, item_ids=outfit_item_ids,
        constraints=StylingConstraints(locked_item_ids=[shoes.id], scene="travel"),
        request_id=uuid.uuid4(), request_fingerprint="saved-suzhou-outfit",
        title="Travel outfit", reason="For two days in Suzhou",
    )
    headers = {"X-User-Id": str(user_id)}
    request = {
        "destination": "Suzhou", "days": 2, "scenes": ["casual"],
        "conversation_id": str(conversation.id), "expected_revision": revision.revision,
        "request_id": str(uuid.uuid4()),
    }
    if max_items is not None:
        request["max_items"] = max_items
    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post("/v1/packing-lists", headers=headers, json=request)
        assert created.status_code == 200, created.text
        trip = created.json()
        trip_id = trip["packing_list_id"]
        assert trip.get("max_items") == max_items
        assert trip["conversation_id"] == str(conversation.id)
        assert trip["styling_revision_id"] == str(revision.id)
        assert trip["plan"]["daily_outfits"][0]["item_ids"] == [str(item_id) for item_id in outfit_item_ids]
        assert [row["item_id"] for row in trip["items"] if row["day"] == 1] == [
            str(item_id) for item_id in outfit_item_ids
        ]

        # A later outfit edit leaves the list linked to the version it used.
        revised = await styling.revise(
            conversation_id=conversation.id, expected_revision=revision.revision,
            request_id=uuid.uuid4(), replace=(top.id, spare_top.id),
            locked_item_ids=None, excluded_item_ids=None,
        )
        assert revised.id != revision.id
        fetched = await client.get(f"/v1/packing-lists/{trip_id}", headers=headers)
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["styling_revision_id"] == str(revision.id)

        # The conversation's description follows edits to the saved checklist.
        edited_items = [{"item_id": str(spare_top.id), "day": 2, "scene": "casual"}]
        patched = await client.patch(
            f"/v1/packing-lists/{trip_id}", headers=headers, json={"items": edited_items},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["plan"] is None
        assert patched.json().get("max_items") == max_items

        retried = await client.post("/v1/packing-lists", headers=headers, json=request)
        assert retried.status_code == 200, retried.text
        assert retried.json() == patched.json()
        different_trip = await client.post(
            "/v1/packing-lists", headers=headers, json={**request, "destination": "Hangzhou"},
        )
        assert different_trip.status_code == 409
        assert different_trip.json()["data"]["reason"] == "packing_request_conflict"

        changed_limit = await client.post(
            "/v1/packing-lists", headers=headers, json={**request, "max_items": 4},
        )
        assert changed_limit.status_code == 409
        assert changed_limit.json()["data"]["reason"] == "packing_request_conflict"

        standalone = await client.post(
            "/v1/packing-lists", headers=headers, json={"days": 1, "scenes": ["casual"]},
        )
        assert standalone.status_code == 200, standalone.text
        assert standalone.json()["conversation_id"] is None

    saved = await packing_generate.load_conversation_packing_list(db_session, user_id, conversation.id)
    assert saved is not None and str(saved.id) == trip_id
    description = await packing_generate.describe_packing_list(db_session, saved, "en-US")
    assert description == {
        "packing_list_id": trip_id, "destination": "Suzhou", "days": 2,
        "daily_outfits": [{"day": 2, "items": [{
            "item_id": str(spare_top.id), "name": "Spare knit", "category": "top",
        }]}],
    }
    assert await packing_generate.load_conversation_packing_list(db_session, uuid.uuid4(), conversation.id) is None


async def test_linked_trip_requires_owned_current_saved_outfit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_planner(monkeypatch, designer_sessions=True)
    owner_id = uuid.uuid4()
    caller_id = uuid.uuid4()
    await _ensure_user(db_session, owner_id)
    await _ensure_user(db_session, caller_id)
    styling = StylingService(db_session, owner_id)
    conversation = await styling.conversations.create_conversation(user_id=owner_id)
    payload = {"days": 2, "scenes": ["casual"], "conversation_id": str(conversation.id)}
    app = _build_app(db_session)
    owner_headers = {"X-User-Id": str(owner_id)}
    async with _client(app) as client:
        foreign = await client.post("/v1/packing-lists", headers={"X-User-Id": str(caller_id)}, json=payload)
        assert foreign.status_code == 404
        empty = await client.post("/v1/packing-lists", headers=owner_headers, json=payload)
        assert empty.status_code == 409

        top = await _seed_item(db_session, owner_id, "top")
        top.season_tags = {"tags": ["winter"]}
        bottom = await _seed_item(db_session, owner_id, "bottom")
        shoes = await _seed_item(db_session, owner_id, "shoes")
        revision = await styling.save_draft(
            conversation_id=conversation.id, expected_revision=0, item_ids=[top.id, bottom.id, shoes.id],
            constraints=StylingConstraints(scene="travel"), request_id=uuid.uuid4(), request_fingerprint="saved-outfit",
            title="Travel outfit", reason="Test",
        )
        stale = await client.post(
            "/v1/packing-lists", headers=owner_headers,
            json={**payload, "expected_revision": revision.revision + 1},
        )
        assert stale.status_code == 409
        wrong_scene = await client.post(
            "/v1/packing-lists", headers=owner_headers, json={**payload, "scenes": ["business"]},
        )
        assert wrong_scene.status_code == 422
        assert wrong_scene.json()["data"]["reason"] == "packing_scene_mismatch"
        wrong_season = await client.post(
            "/v1/packing-lists", headers=owner_headers, json={**payload, "departure_date": "2026-07-01"},
        )
        assert wrong_season.status_code == 422
        assert wrong_season.json()["data"]["reason"] == "packing_season_mismatch"


async def test_planner_off_leaves_plan_null(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_flag(monkeypatch)  # packing list on, planner off
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    await _seed_item(db_session, user_id, "top")
    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["casual"]},
        )
    assert resp.status_code == 200
    assert resp.json()["plan"] is None


async def test_planner_patch_items_clears_stale_plan(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # BE#69 review: editing items must drop the now-inconsistent planner snapshot.
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    await _seed_item(db_session, user_id, "top")
    await _seed_item(db_session, user_id, "bottom")
    await _seed_item(db_session, user_id, "shoes")
    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["casual"]},
        )
        body = created.json()
        assert body["plan"] is not None  # planner ran
        pl_id = body["packing_list_id"]
        patched = await client.patch(
            f"/v1/packing-lists/{pl_id}",
            headers={"X-User-Id": str(user_id)},
            json={"items": []},
        )
        assert patched.status_code == 200
        assert patched.json()["plan"] is None  # stale plan cleared
        fetched = await client.get(
            f"/v1/packing-lists/{pl_id}", headers={"X-User-Id": str(user_id)}
        )
    assert fetched.json()["plan"] is None


async def test_planner_copy_follows_user_locale_en_us(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    db_session.add(UserSettings(user_id=user_id, locale="en-US"))
    await db_session.flush()
    await _seed_item(db_session, user_id, "top")
    await _seed_item(db_session, user_id, "bottom")
    await _seed_item(db_session, user_id, "shoes")
    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"destination": "Tokyo", "days": 2, "scenes": ["casual"], "weather_hint": "cold and rainy"},
        )
    plan = created.json()["plan"]
    assert plan["summary"] == "2-day Tokyo packing plan (casual)"
    assert plan["weather_summary"] == "cold, rain likely"
    assert plan["packing_items"][0]["reason"].startswith("worn across")


async def test_planner_patch_toggle_packed_keeps_plan(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    await _seed_item(db_session, user_id, "top")
    await _seed_item(db_session, user_id, "bottom")
    await _seed_item(db_session, user_id, "shoes")
    app = _build_app(db_session)
    async with _client(app) as client:
        created = (
            await client.post(
                "/v1/packing-lists",
                headers={"X-User-Id": str(user_id)},
                json={"days": 1, "scenes": ["casual"]},
            )
        ).json()
        pl_id = created["packing_list_id"]
        assert created["plan"] is not None
        items = created["items"]
        items[0]["packed"] = True
        items[0]["notes"] = "wear on the plane"
        toggled = await client.patch(
            f"/v1/packing-lists/{pl_id}",
            headers={"X-User-Id": str(user_id)},
            json={"items": items},
        )
        assert toggled.status_code == 200
        assert toggled.json()["plan"] == created["plan"]  # selection unchanged → plan kept
        assert toggled.json()["items"][0]["packed"] is True

        # Dropping an item changes the selection → plan is cleared.
        changed = await client.patch(
            f"/v1/packing-lists/{pl_id}",
            headers={"X-User-Id": str(user_id)},
            json={"items": items[1:]},
        )
    assert changed.json()["plan"] is None


def test_scene_aliases_resolve_and_unknown_scene_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.application.packing.generate import (
        DEFAULT_CATEGORIES,
        SCENE_CATEGORIES,
        _categories_for_scene,
    )

    # structlog caches bound loggers, so record on a stub instead of capture_logs.
    events: list[tuple[str, str]] = []

    class _Recorder:
        def info(self, event: str, **kw: str) -> None:
            events.append((event, kw["scene"]))

    monkeypatch.setattr(packing_generate, "logger", _Recorder())

    assert _categories_for_scene("commute") == SCENE_CATEGORIES["business"]
    assert _categories_for_scene("Travel") == SCENE_CATEGORIES["casual"]
    assert _categories_for_scene("date") == SCENE_CATEGORIES["dinner"]
    assert _categories_for_scene("leisure") == SCENE_CATEGORIES["casual"]
    assert events == []
    assert _categories_for_scene("skydiving") == DEFAULT_CATEGORIES
    assert events == [("packing.unknown_scene", "skydiving")]


async def test_planner_excludes_recently_worn(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # BE#69 review: the planner path must also honor DB recent-wear history.
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    recent_top = await _seed_item(db_session, user_id, "top")
    fresh_top = await _seed_item(db_session, user_id, "top")
    await _seed_item(db_session, user_id, "bottom")
    await _seed_item(db_session, user_id, "shoes")

    departure = date(2026, 7, 10)
    daily = DailyRecommendation(
        user_id=user_id, recommendation_date=departure, status="ready", generation_source="manual"
    )
    db_session.add(daily)
    await db_session.flush()
    outfit = Outfit(
        daily_recommendation_id=daily.id, user_id=user_id, outfit_type="safe",
        title="Worn", reason_text="x", score_total=0.5, rank_order=1,
        created_at=datetime.now(UTC),
    )
    db_session.add(outfit)
    await db_session.flush()
    db_session.add(
        OutfitItem(
            outfit_id=outfit.id, item_id=recent_top.id, role="top",
            display_order=1, created_at=datetime.now(UTC),
        )
    )
    db_session.add(
        WearHistory(
            user_id=user_id, outfit_id=outfit.id, worn_date=date(2026, 7, 7),
            selected_at=datetime.now(UTC), created_at=datetime.now(UTC),
        )
    )
    await db_session.flush()

    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 2, "scenes": ["casual"], "departure_date": "2026-07-10"},
        )
    assert resp.status_code == 200
    plan = resp.json()["plan"]
    referenced = {iid for d in plan["daily_outfits"] for iid in d["item_ids"]}
    assert str(recent_top.id) not in referenced  # recently worn, excluded
    assert str(fresh_top.id) in referenced  # the un-worn top is used instead


async def test_wear_after_departure_not_treated_as_recent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # BE#69 review: a wear-history row dated AFTER the trip anchor must not drop
    # the item from candidates (the window is bounded at the anchor).
    _enable_flag(monkeypatch)  # legacy path; same shared recent-wear query
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    top = await _seed_item(db_session, user_id, "top")
    await _seed_item(db_session, user_id, "bottom")
    await _seed_item(db_session, user_id, "shoes")

    departure = date(2026, 7, 10)
    daily = DailyRecommendation(
        user_id=user_id, recommendation_date=departure, status="ready", generation_source="manual"
    )
    db_session.add(daily)
    await db_session.flush()
    outfit = Outfit(
        daily_recommendation_id=daily.id, user_id=user_id, outfit_type="safe",
        title="Future wear", reason_text="x", score_total=0.5, rank_order=1,
        created_at=datetime.now(UTC),
    )
    db_session.add(outfit)
    await db_session.flush()
    db_session.add(
        OutfitItem(
            outfit_id=outfit.id, item_id=top.id, role="top",
            display_order=1, created_at=datetime.now(UTC),
        )
    )
    db_session.add(
        WearHistory(
            user_id=user_id, outfit_id=outfit.id, worn_date=date(2026, 7, 12),  # AFTER departure
            selected_at=datetime.now(UTC), created_at=datetime.now(UTC),
        )
    )
    await db_session.flush()

    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["casual"], "departure_date": "2026-07-10"},
        )
    assert resp.status_code == 200
    picked = {item["item_id"] for item in resp.json()["items"]}
    assert str(top.id) in picked  # future-dated wear did NOT exclude it


async def test_planner_plan_gated_by_flag_on_read(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # BE#68 review: a persisted plan must stop surfacing once the planner flag is
    # off, even while ENABLE_PACKING_LIST stays on — flag-off is a clean rollback.
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    await _seed_item(db_session, user_id, "top")
    await _seed_item(db_session, user_id, "bottom")
    await _seed_item(db_session, user_id, "shoes")
    app = _build_app(db_session)
    async with _client(app) as client:
        created = await client.post(
            "/v1/packing-lists",
            headers={"X-User-Id": str(user_id)},
            json={"days": 1, "scenes": ["casual"]},
        )
        pl_id = created.json()["packing_list_id"]
        assert created.json()["plan"] is not None  # planner on → plan present

        # Flip the planner flag off (packing-list endpoint stays enabled).
        monkeypatch.setattr(
            packing_list, "get_settings", lambda: Settings(APP_ENV="dev", ENABLE_PACKING_LIST=True)
        )
        fetched = await client.get(
            f"/v1/packing-lists/{pl_id}", headers={"X-User-Id": str(user_id)}
        )
    assert fetched.status_code == 200
    assert fetched.json()["plan"] is None  # gated off on read


async def test_six_piece_trip_round_trips_and_rejects_a_seventh_distinct_item_on_edit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    formal = await _seed_item(db_session, user_id, "top")
    formal.formality_score = 90
    other_tops = [await _seed_item(db_session, user_id, "top") for _ in range(3)]
    for item in other_tops:
        item.formality_score = 15
    bottoms = [await _seed_item(db_session, user_id, "bottom") for _ in range(2)]
    shoes = await _seed_item(db_session, user_id, "shoes")
    wardrobe = [formal, *other_tops, *bottoms, shoes]
    owned = {str(item.id): item.category for item in wardrobe}
    await db_session.flush()
    headers = {"X-User-Id": str(user_id)}
    scenes = ["casual", "business", "casual"]
    async with _client(_build_app(db_session)) as client:
        created = await client.post(
            "/v1/packing-lists", headers=headers,
            json={"destination": "Shanghai", "days": 3, "scenes": scenes, "max_items": 6},
        )
        assert created.status_code == 200, created.text
        trip = created.json()
        url = f"/v1/packing-lists/{trip['packing_list_id']}"
        assert (await client.get(url, headers=headers)).json() == trip
        assert trip["max_items"] == 6
        daily = trip["plan"]["daily_outfits"]
        assert [(d["day"], d["occasion"]) for d in daily] == list(enumerate(scenes, start=1))
        assert str(formal.id) in daily[1]["item_ids"]
        for day in daily:
            assert {owned[item_id] for item_id in day["item_ids"]} >= {"top", "bottom", "shoes"}
        usage = {iid for day in daily for iid in day["item_ids"]}
        assert len(usage) <= 6
        assert sorted(row["item_id"] for row in trip["plan"]["packing_items"]) == sorted(usage)
        assert [(row["day"], row["scene"], row["item_id"]) for row in trip["items"]] == [
            (d["day"], d["occasion"], iid) for d in daily for iid in d["item_ids"]
        ]

        # Every worn copy of the same shoe is one physical item. Marking it packed preserves the plan.
        checked = [{**row, "packed": row["item_id"] == str(shoes.id)} for row in trip["items"]]
        assert sum(row["packed"] for row in checked) == 3
        toggled = await client.patch(url, headers=headers, json={"items": checked})
        assert toggled.status_code == 200, toggled.text
        assert toggled.json()["items"] == checked
        assert toggled.json()["plan"] == trip["plan"]

        # A manual selection invalidates the generated snapshot. Its cap still applies to future edits.
        trimmed = checked[:1]
        edited = await client.patch(url, headers=headers, json={"items": trimmed})
        assert edited.status_code == 200, edited.text
        assert edited.json()["plan"] is None and edited.json()["max_items"] == 6
        too_many = [{"item_id": iid, "day": 1, "scene": "casual"} for iid in owned]
        assert len(too_many) == 7
        rejected = await client.patch(url, headers=headers, json={"items": too_many, "status": "confirmed"})
        assert rejected.status_code == 422
        assert rejected.json()["data"]["reason"] == "packing_item_limit_exceeded"
        assert (await client.get(url, headers=headers)).json() == edited.json()


async def test_unavailable_or_invalid_caps_do_not_create_an_uncapped_list(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_flag(monkeypatch)
    settings = Settings(APP_ENV="dev", ENABLE_PACKING_LIST=True, ENABLE_PACKING_PLANNER=False)
    monkeypatch.setattr(packing_generate, "get_settings", lambda: settings)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    headers = {"X-User-Id": str(user_id)}
    request = {"days": 3, "scenes": ["casual", "business", "casual"]}
    async with _client(_build_app(db_session)) as client:
        unavailable = await client.post("/v1/packing-lists", headers=headers, json={**request, "max_items": 6})
        assert unavailable.status_code == 503
        assert unavailable.json()["data"]["reason"] == "packing_planner_unavailable"
        _enable_planner(monkeypatch)
        for limit in (-1, 0, True, 1.5):
            invalid = await client.post("/v1/packing-lists", headers=headers, json={**request, "max_items": limit})
            assert invalid.status_code == 422, invalid.text
        assert (await client.get("/v1/packing-lists", headers=headers)).json() == []


@pytest.mark.parametrize("has_shoes", [False, True])
async def test_incomplete_trips_explain_each_unwearable_day_after_reopening(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, has_shoes: bool,
) -> None:
    _enable_planner(monkeypatch)
    user_id = uuid.uuid4()
    await _ensure_user(db_session, user_id)
    categories = ["top", "bottom"] + (["shoes"] if has_shoes else [])
    for category in categories:
        garment = await _seed_item(db_session, user_id, category)
        garment.formality_score = 10
    await db_session.flush()
    headers = {"X-User-Id": str(user_id)}
    async with _client(_build_app(db_session)) as client:
        created = await client.post(
            "/v1/packing-lists", headers=headers,
            json={"days": 3, "scenes": ["casual", "business", "casual"], "max_items": 6},
        )
        assert created.status_code == 200, created.text
        trip = created.json()
        fetched = await client.get(f"/v1/packing-lists/{trip['packing_list_id']}", headers=headers)
        assert fetched.status_code == 200
        assert fetched.json()["plan"] == trip["plan"]
    plan = trip["plan"]
    scheduled = {d["day"] for d in plan["daily_outfits"] if d["item_ids"]}
    expected_days = {1, 3} if has_shoes else set()
    assert scheduled == expected_days
    assert {row["day"] for row in trip["items"]} == expected_days
    category = "formal" if has_shoes else "shoes"
    assert {
        gap["day"] for gap in plan["missing_items"] if gap["category"] == category and gap["reason"].strip()
    } == {1, 2, 3} - expected_days
