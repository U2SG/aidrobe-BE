import uuid
from datetime import date
from itertools import permutations
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.recommendations.engine import RelationshipEdge
from app.application.recommendations.generator import RecommendationGenerator
from app.common.enums import Category, ItemStatus
from app.config.settings import Settings
from app.infrastructure.persistence.models.recommendation import Outfit, OutfitItem
from app.infrastructure.persistence.models.user import User
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.persistence.repositories.recommendation_repo import (
    SqlAlchemyRecommendationRepository,
)
from app.infrastructure.persistence.repositories.wardrobe_relationship_repo import (
    SqlAlchemyWardrobeRelationshipRepository,
)


async def _seed_user_and_items(
    session: AsyncSession,
) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    user = User()
    session.add(user)
    await session.flush()
    ids: dict[str, uuid.UUID] = {}
    for key, title, category, color in [
        ("red", "Red shirt", Category.TOP.value, "red"),
        ("blue", "Blue shirt", Category.TOP.value, "blue"),
        ("black", "Black pants", Category.BOTTOM.value, "black"),
        ("shoes", "Brown shoes", Category.SHOES.value, "brown"),
    ]:
        item = WardrobeItem(
            user_id=user.id,
            title=title,
            category=category,
            color_main=color,
            status=ItemStatus.WEARABLE.value,
        )
        session.add(item)
        await session.flush()
        ids[key] = item.id
    return user.id, ids


async def _seed_relationships(
    session: AsyncSession,
    ids: dict[str, uuid.UUID],
) -> None:
    repo = SqlAlchemyWardrobeRelationshipRepository(session)
    await repo.upsert_relationship(
        source_item_id=ids["red"],
        target_item_id=ids["black"],
        relationship_type="user_rejected_pairing",
        score=-1.0,
        confidence=1.0,
        source="user_feedback",
    )
    await repo.upsert_relationship(
        source_item_id=ids["blue"],
        target_item_id=ids["black"],
        relationship_type="user_approved_pairing",
        score=1.0,
        confidence=1.0,
        source="user_feedback",
    )


async def _ranked_outfits(session: AsyncSession, daily_id: uuid.UUID) -> list[Outfit]:
    return list(
        await session.scalars(
            select(Outfit)
            .where(Outfit.daily_recommendation_id == daily_id)
            .order_by(Outfit.rank_order)
        )
    )


async def _outfit_item_ids(session: AsyncSession, outfit_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        await session.scalars(
            select(OutfitItem.item_id).where(OutfitItem.outfit_id == outfit_id)
        )
    )


async def test_wardrobe_graph_boosts_and_penalizes_ranking_when_flag_on(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, ids = await _seed_user_and_items(db_session)
    await _seed_relationships(db_session, ids)
    monkeypatch.setattr(
        "app.application.recommendations.generator.get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_WARDROBE_GRAPH=True),
    )

    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, date(2026, 5, 1), "manual")

    outfits = await _ranked_outfits(db_session, daily.id)
    rank1_item_ids = await _outfit_item_ids(db_session, outfits[0].id)
    assert ids["blue"] in rank1_item_ids
    assert ids["red"] not in rank1_item_ids
    assert isinstance(daily.score_breakdown, dict)
    safe_breakdown: Any = daily.score_breakdown["safe"]
    assert safe_breakdown["wardrobe_graph_boost"] > 0


async def test_wardrobe_graph_does_not_change_ranking_when_flag_off(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id, ids = await _seed_user_and_items(db_session)
    await _seed_relationships(db_session, ids)
    monkeypatch.setattr(
        "app.application.recommendations.generator.get_settings",
        lambda: Settings(APP_ENV="dev", ENABLE_WARDROBE_GRAPH=False),
    )

    daily = await RecommendationGenerator(
        SqlAlchemyRecommendationRepository(db_session)
    ).generate_for_user(user_id, date(2026, 5, 1), "manual")

    outfits = await _ranked_outfits(db_session, daily.id)
    rank1_item_ids = await _outfit_item_ids(db_session, outfits[0].id)
    assert ids["red"] in rank1_item_ids
    assert isinstance(daily.score_breakdown, dict)
    for breakdown in daily.score_breakdown.values():
        assert "wardrobe_graph_boost" not in breakdown
        assert "wardrobe_graph_penalty" not in breakdown


@pytest.mark.parametrize("size,enabled,expected_reads", [(0, True, 0), (1, True, 1), (200, True, 1), (200, False, 0)])
async def test_graph_read_budget_is_independent_of_wardrobe_size(
    db_session: AsyncSession, size: int, enabled: bool, expected_reads: int,
) -> None:
    owner = User()
    db_session.add(owner)
    await db_session.flush()
    items = [
        WardrobeItem(user_id=owner.id, title="shirt", category=Category.TOP.value, color_main="blue")
        for _ in range(size)
    ]
    db_session.add_all(items)
    await db_session.flush()

    connection = (await db_session.connection()).sync_connection
    reads = 0

    def count_read(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        nonlocal reads
        if statement.lstrip().upper().startswith("SELECT") and "wardrobe_item_relationships" in statement:
            reads += 1

    repo = SqlAlchemyWardrobeRelationshipRepository(db_session)
    event.listen(connection, "before_cursor_execute", count_read)
    try:
        if enabled:
            for item in items:
                await repo.positive_pairs(item.id)
                await repo.rejected_pairs(item.id)
        legacy_reads = reads
        reads = 0
        edges = await RecommendationGenerator(SqlAlchemyRecommendationRepository(db_session))._load_relationship_edges(
            owner.id, repo, items,
            Settings(APP_ENV="dev", ENABLE_WARDROBE_GRAPH=enabled),
        )
    finally:
        event.remove(connection, "before_cursor_execute", count_read)
    assert edges == []
    assert legacy_reads == (2 * size if enabled else 0)
    assert reads == expected_reads


async def test_graph_read_preserves_legacy_edge_order_thresholds_and_owner(db_session: AsyncSession) -> None:
    owner, ids = await _seed_user_and_items(db_session)
    _, outside = await _seed_user_and_items(db_session)
    repo = SqlAlchemyWardrobeRelationshipRepository(db_session)
    # The third item belongs to the owner but is outside the requested snapshot.
    red, blue, black = ids["red"], ids["blue"], ids["black"]
    seeded = [
        (red, blue, "pairs_well", 0.3), (red, blue, "avoid_pairing", 0.7),
        (red, black, "neutral", -0.31), (blue, black, "user_approved_pairing", 0.29),
        (blue, black, "neutral", -0.3), (blue, black, "pairs_well", 0.95),
        (red, black, "user_approved_pairing", -0.8),
        (blue, outside["red"], "pairs_well", 1.0),
        (outside["blue"], outside["black"], "avoid_pairing", -1.0),
    ]
    for left, right, kind, score in seeded:
        await repo.upsert_relationship(source_item_id=left, target_item_id=right, relationship_type=kind,
                                       score=score, confidence=0.9, source="llm")

    owned_items = await db_session.scalars(select(WardrobeItem).where(WardrobeItem.user_id == owner))
    items = {item.id: item for item in owned_items}
    generator = RecommendationGenerator(SqlAlchemyRecommendationRepository(db_session))
    for indices in permutations((red, blue)):
        expected: list[RelationshipEdge] = []
        for item_id in (*indices, indices[0]):
            for row in [*await repo.positive_pairs(item_id), *await repo.rejected_pairs(item_id)]:
                edge = RelationshipEdge(str(row.source_item_id), str(row.target_item_id), row.relationship_type,
                                        row.score, row.confidence)
                if row.source_item_id in items and row.target_item_id in items and edge not in expected:
                    expected.append(edge)
        assert len(expected) == 5
        actual = await generator._load_relationship_edges(
            owner, repo, [items[i] for i in (*indices, indices[0])],
            Settings(APP_ENV="dev", ENABLE_WARDROBE_GRAPH=True),
        )
        assert actual == expected


async def test_equal_score_edges_have_repeatable_trace_order(db_session: AsyncSession) -> None:
    owner, ids = await _seed_user_and_items(db_session)
    repo = SqlAlchemyWardrobeRelationshipRepository(db_session)
    positives = []
    rejections = []
    for partner in ("blue", "black"):
        for kind, group in (("pairs_well", positives), ("avoid_pairing", rejections)):
            row = await repo.upsert_relationship(
                source_item_id=ids["red"], target_item_id=ids[partner], relationship_type=kind,
                score=0.5, confidence=1.0, source="user_feedback",
            )
            group.append(row)
    shirt = await db_session.get(WardrobeItem, ids["red"])
    assert shirt is not None
    edges = await RecommendationGenerator(SqlAlchemyRecommendationRepository(db_session))._load_relationship_edges(
        owner, repo, [shirt], Settings(APP_ENV="dev", ENABLE_WARDROBE_GRAPH=True),
    )
    # Positive edges precede explicit rejections even at the same score. Within each
    # group the persistent row ID resolves ties independently of the Postgres plan.
    expected = [
        RelationshipEdge(
            str(row.source_item_id), str(row.target_item_id), row.relationship_type, row.score, row.confidence,
        )
        for group in (positives, rejections)
        for row in sorted(group, key=lambda r: r.id)
    ]
    assert edges == expected
