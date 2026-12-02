import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.design_types import StylingConstraints
from app.application.ask.styling import StylingService, fingerprint
from app.application.recommendations.generator import RecommendationGenerator
from app.common import error_codes
from app.infrastructure.persistence.models.ask_conversation import AskConversation, AskStylingRevision
from app.infrastructure.persistence.models.recommendation import DailyRecommendation, Outfit, OutfitItem
from app.infrastructure.persistence.repositories.recommendation_repo import SqlAlchemyRecommendationRepository
from app.infrastructure.persistence.session import get_db_session
from app.presentation.api.v1.routers import recommendations
from tests.api.test_designer_sessions import _setup


async def _saved_designs(session: AsyncSession, user_id: uuid.UUID) -> list[list[tuple[Any, ...]]]:
    statements = [
        select(AskConversation.id, AskConversation.styling_revision, AskConversation.design_constraints)
        .where(AskConversation.user_id == user_id).order_by(AskConversation.id),
        select(AskStylingRevision.id, AskStylingRevision.outfit_id, AskStylingRevision.recommendation_id,
               AskStylingRevision.request_id, AskStylingRevision.revision)
        .where(AskStylingRevision.user_id == user_id).order_by(AskStylingRevision.id),
        select(DailyRecommendation.id, DailyRecommendation.revision, DailyRecommendation.is_current)
        .where(DailyRecommendation.user_id == user_id).order_by(DailyRecommendation.id),
        select(Outfit.id, Outfit.daily_recommendation_id).where(Outfit.user_id == user_id).order_by(Outfit.id),
        select(OutfitItem.id, OutfitItem.outfit_id, OutfitItem.role, OutfitItem.item_id).join(Outfit)
        .where(Outfit.user_id == user_id).order_by(OutfitItem.id),
    ]
    return [[tuple(row) for row in await session.execute(stmt)] for stmt in statements]


@pytest.mark.parametrize("entrypoint", ["ask", "today"])
async def test_self_replacement_never_writes_and_a_real_edit_is_replayable(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    app, user_id, items, _, _ = await _setup(db_session, monkeypatch)
    headers = {"X-User-Id": str(user_id)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", headers=headers) as client:
        if entrypoint == "ask":
            design = await client.post("/v1/ask", json={
                "question": "帮我搭一套衣服", "design_mode": True, "request_id": str(uuid.uuid4()),
            })
            assert design.status_code == 200, design.text
            styling = design.json()["styling"]
            outfit = styling["outfit"]
            endpoint = f"/v1/ask/conversations/{styling['conversation_id']}/outfit-revisions"
        else:
            # A normal daily has no conversation. An invalid edit must not open one.
            now = datetime(2026, 7, 1, 9, tzinfo=UTC)
            monkeypatch.setattr(recommendations, "utc_now", lambda: now)
            await RecommendationGenerator(SqlAlchemyRecommendationRepository(db_session)).generate_for_user(
                user_id, now.date(), "nightly",
            )
            today = await client.get("/v1/recommendations/today")
            assert today.status_code == 200, today.text
            outfit = today.json()["data"]["outfits"][0]
            endpoint = f"/v1/recommendations/outfits/{outfit['outfit_id']}/revisions"

        def request(old: str, new: str) -> dict[str, Any]:
            pair = {"item_id": old, "replacement_item_id": new}
            mutation = {"expected_revision": 1, "replace": pair} if entrypoint == "ask" else pair
            return {"request_id": str(uuid.uuid4()), **mutation}

        # Observe the same transaction before a rollback could erase a stray INSERT.
        async def observed_session() -> AsyncSession:
            return db_session

        app.dependency_overrides[get_db_session] = observed_session
        before = await _saved_designs(db_session, user_id)
        roles = {piece["category"]: piece["item_id"] for piece in outfit["items"]}
        for role in ("top", "bottom", "shoes"):
            same = request(roles[role], roles[role])
            for _ in range(2):
                denied = await client.post(endpoint, json=same)
                assert denied.status_code == 422, denied.text
                assert denied.json()["code"] == error_codes.VALIDATION_ERROR
                assert denied.json()["data"]["reason"] == "same_replacement_item"
            assert await _saved_designs(db_session, user_id) == before

        spare = next(str(item.id) for item in items if item.category == "shoes" and str(item.id) != roles["shoes"])
        edit = request(roles["shoes"], spare)
        swapped = await client.post(endpoint, json=edit)
        assert swapped.status_code == 200, swapped.text
        result = swapped.json()
        new_outfit = result["outfit"]
        assert new_outfit["outfit_id"] != outfit["outfit_id"]
        assert {piece["category"]: piece["item_id"] for piece in new_outfit["items"]} == {**roles, "shoes": spare}
        if entrypoint == "ask":
            assert result["revision"] == 2 and result["status"] == "draft"
        else:
            assert result["status"] == "adopted" and result["recommendation_revision"] == 2
        after = await _saved_designs(db_session, user_id)
        assert after != before
        replay = await client.post(endpoint, json=edit)
        assert replay.status_code == 200 and replay.json() == result
        collision = await client.post(endpoint, json={**request(spare, spare), "request_id": edit["request_id"]})
        assert collision.status_code == 409 and "request_id" in collision.json()["message"]
        assert await _saved_designs(db_session, user_id) == after
        if entrypoint == "ask":
            locked = await client.post(endpoint, json={
                "expected_revision": result["revision"], "request_id": str(uuid.uuid4()), "locked_item_ids": [spare],
            })
            assert locked.status_code == 200, locked.text
            assert locked.json()["constraints"]["locked_item_ids"] == [spare]
            assert locked.json()["outfit"]["items"] == new_outfit["items"]


async def test_previously_accepted_self_edit_replays_its_saved_revision(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, user_id, _, _, _ = await _setup(db_session, monkeypatch)
    headers = {"X-User-Id": str(user_id)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", headers=headers) as client:
        design = await client.post("/v1/ask", json={
            "question": "帮我搭一套衣服", "design_mode": True, "request_id": str(uuid.uuid4()),
        })
        assert design.status_code == 200, design.text
        styling = design.json()["styling"]
        conversation_id = uuid.UUID(styling["conversation_id"])
        item_ids = [uuid.UUID(piece["item_id"]) for piece in styling["outfit"]["items"]]
        same_id = item_ids[0]
        request_id = uuid.uuid4()
        # Materialize what the old service stored: a distinct version whose items did not change.
        saved = await StylingService(db_session, user_id).save_draft(
            conversation_id=conversation_id, expected_revision=1, item_ids=item_ids,
            constraints=StylingConstraints.model_validate(styling["constraints"]), request_id=request_id,
            request_fingerprint=fingerprint("revise", conversation_id=conversation_id, expected_revision=1,
                                            replace=(same_id, same_id), locked_item_ids=None, excluded_item_ids=None),
            title="Saved outfit", reason="Legacy revision",
        )
        before = await _saved_designs(db_session, user_id)
        response = await client.post(f"/v1/ask/conversations/{conversation_id}/outfit-revisions", json={
            "request_id": str(request_id), "expected_revision": 1,
            "replace": {"item_id": str(same_id), "replacement_item_id": str(same_id)},
        })
        assert response.status_code == 200, response.text
        assert response.json()["outfit"]["outfit_id"] == str(saved.outfit_id)
        assert response.json()["revision"] == saved.revision == 2
        assert await _saved_designs(db_session, user_id) == before
