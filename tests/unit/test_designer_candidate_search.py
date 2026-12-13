"""A bounded candidate sample is not an outfit approval."""

from datetime import date
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.butler import AskButler
from app.application.ask.candidate_search import (
    DESIGNER_SAMPLE_LIMIT,
    color_cues,
    plan_feasible_sets,
    position_fingerprint,
    sample_designer_candidates,
)
from app.application.ask.design_types import StylingConstraints
from app.application.ports.llm_context import DESIGNER_CANDIDATE_POLICY_VERSION, ask_execution_policy
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from tests.unit.test_designer_scheduling import TODAY, policy


def piece(owner, category, color, *, season="all_season", status="wearable", fit="unknown", style="minimal"):
    return WardrobeItem(
        id=uuid4(), user_id=owner, title=f"{category}-{color}", category=category, color_main=color,
        status=status, fit_status=fit, style_tags=[style], season_tags={"tags": [season]}, formality_score=30,
    )


def test_large_pool_sample_keeps_rare_requested_color_season_and_category_coverage():
    owner = uuid4()
    pool = [piece(owner, "top", "white") for _ in range(120)]
    pool += [piece(owner, "bottom", "black") for _ in range(100)]
    pool += [piece(owner, "shoes", "white") for _ in range(60)]
    blue = piece(owner, "bottom", "blue")
    pool += [blue, piece(owner, "bottom", "blue", season="summer"), piece(owner, "bottom", "blue", status="dirty")]
    locked = piece(owner, "top", "gray", season="summer")
    query = "室内通勤，白色上衣，黑色或蓝色裤子，白鞋。"
    args = dict(question=query, target=TODAY, target_style="minimal", excluded=set())
    sampled = sample_designer_candidates(pool, [locked], **args)
    assert len(sampled) == DESIGNER_SAMPLE_LIMIT
    assert sampled[0] is locked and blue in sampled
    assert {"top", "bottom", "shoes"}.issubset({item.category for item in sampled})
    assert all(item.status == "wearable" for item in sampled)
    assert all(item.season_tags != {"tags": ["summer"]} for item in sampled[1:])
    assert [item.id for item in sampled] == [item.id for item in sample_designer_candidates(pool, [locked], **args)]
    assert position_fingerprint([item.id for item in sampled]) != position_fingerprint(
        [item.id for item in reversed(sampled)]
    )


def test_literal_color_mentions_are_only_retrieval_cues():
    assert color_cues("avoid black; blue or white") == {"black", "blue", "white"}
    assert color_cues("黑色或蓝色裤子，白鞋") == {"black", "blue", "white"}
    assert color_cues("greenish and blackout") == set()


async def test_sampled_preflight_offers_distinct_scope_feasible_candidates_not_approvals():
    owner = uuid4()
    top, black, blue, shoes, old, dirty = [
        piece(owner, category, color, season=season, status=status)
        for category, color, season, status in (
            ("top", "white", "all_season", "wearable"), ("bottom", "black", "all_season", "wearable"),
            ("bottom", "blue", "all_season", "wearable"), ("shoes", "white", "all_season", "wearable"),
            ("bottom", "gray", "summer", "wearable"), ("bottom", "beige", "all_season", "dirty"),
        )
    ]
    items = [top, black, blue, shoes, old, dirty]
    items += [piece(owner, "top", "white") for _ in range(12)]
    agent = AskButler(
        AsyncSession(), owner, items, today=TODAY, location=None, weather=None, lang="zh",
        focused_item_id=None, excluded_ids=set(), context=None,
        design_constraints=StylingConstraints(scene="commute", target_date=TODAY),
        question="室内通勤，比较黑色裤子和蓝色裤子两套完整搭配。",
        candidate_snapshot_sampled=True,
    )
    with ask_execution_policy(policy(DESIGNER_CANDIDATE_POLICY_VERSION)):
        result = await agent.execute_with_identity("update_design_brief", {})
    assert result.content["updated"] is True
    probe = result.content["candidate_probe"]
    assert probe["sampled"] is True and len(probe["position_sets"]) <= 4
    assert {items[index - 1].color_main for refs in probe["position_sets"] for index in refs
            if items[index - 1].category == "bottom"} == {"black", "blue"}
    assert all(5 not in refs and 6 not in refs for refs in probe["position_sets"])
    assert not agent._checked
    assert result.replay_context_sha256 == agent.candidate_fingerprint()


async def test_sampled_local_change_preserves_exact_other_slots():
    owner = uuid4()
    items = [
        piece(owner, "top", "white"), piece(owner, "bottom", "black"),
        piece(owner, "shoes", "white"), piece(owner, "bottom", "blue"),
        piece(owner, "bottom", "blue", season="summer"),
    ] + [piece(owner, "top", "gray") for _ in range(13)]
    agent = AskButler(
        AsyncSession(), owner, items, today=TODAY, location=None, weather=None, lang="zh",
        focused_item_id=None, excluded_ids=set(), context=None,
        design_constraints=StylingConstraints(scene="commute", target_date=TODAY),
        question="室内通勤，只换黑色裤子为蓝色裤子，上衣和鞋子保持不变。",
        current_outfit_ids=[item.id for item in items[:3]], candidate_snapshot_sampled=True,
    )
    with ask_execution_policy(policy(DESIGNER_CANDIDATE_POLICY_VERSION)):
        result = await agent.update_design_brief({"change_positions": [2]})
    assert result.content["updated"] is True
    assert result.content["candidate_probe"]["position_sets"] == [[1, 3, 4]]
    assert not agent._checked


def test_probe_hard_limit_and_no_feasible_set_do_not_claim_coverage():
    owner = uuid4()
    items = [piece(owner, "top", "white") for _ in range(19)]
    args = dict(target=date(2026, 12, 13), excluded=set(), question="室内通勤", target_style=None,
                preferences={}, feasible=lambda _: True)
    assert plan_feasible_sets(items, {item.id: i for i, item in enumerate(items, 1)}, **args) == []
    assert plan_feasible_sets(items[:18], {item.id: i for i, item in enumerate(items[:18], 1)}, **args) == []
