"""Plan-aware scheduling uses actual candidate coverage, not inferred model success."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.butler import AskButler, explicit_indoor_design
from app.application.ask.design_types import StylingConstraints
from app.application.ports.llm_context import (
    DESIGNER_SCHEDULER_POLICY_VERSION,
    GROUNDED_OUTFIT_POLICY_VERSION,
    RANKED_OUTFIT_POLICY_VERSION,
    AskExecutionPolicy,
    ask_execution_policy,
)
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

TODAY = date(2026, 12, 13)


def policy(version: str = DESIGNER_SCHEDULER_POLICY_VERSION) -> AskExecutionPolicy:
    return AskExecutionPolicy(
        provider="qwen", model="qwen3.8-flash", route_mode="static", route_reason="static_provider",
        complexity_score=2, max_rounds=5, max_total_tokens=16_000,
        max_output_tokens_per_round=2048, timeout_seconds=30, policy_version=version,
    )


def pieces() -> list[WardrobeItem]:
    owner = uuid4()
    return [
        WardrobeItem(
            id=uuid4(), user_id=owner, title=f"{color} {category}", category=category, color_main=color,
            status=status, fit_status="unknown", season_tags={"tags": [season]}, formality_score=30,
        )
        for category, color, season, status in (
            ("top", "white", "all_season", "wearable"),
            ("bottom", "black", "all_season", "wearable"),
            ("bottom", "blue", "all_season", "wearable"),
            ("shoes", "white", "all_season", "wearable"),
            ("bottom", "red", "summer", "wearable"),
            ("bottom", "gray", "all_season", "dirty"),
        )
    ]


def butler(items, question, *, complete=True, current=(), target_date=TODAY) -> AskButler:
    return AskButler(
        AsyncSession(), items[0].user_id, items, today=TODAY, location=None, weather=None, lang="zh",
        focused_item_id=None, excluded_ids=set(), context=None,
        design_constraints=StylingConstraints(scene="commute", target_date=target_date),
        current_outfit_ids=list(current), question=question, candidate_snapshot_complete=complete,
    )


async def test_complete_small_wardrobe_has_feasible_sets_but_no_approvals():
    items = pieces()
    agent = butler(items, "室内通勤，搭配一套完整的穿搭。")
    with ask_execution_policy(policy()):
        result = await agent.update_design_brief({})
    assert result.content["updated"]
    assert result.content["candidate_probe"]["position_sets"] == [[1, 2, 4], [1, 3, 4]]
    assert not agent._checked


async def test_local_adjustment_probe_respects_preserved_slots_and_replacement():
    items = pieces()
    agent = butler(
        items, "室内通勤，只换裤子，其他保持不变。",
        current=[items[0].id, items[1].id, items[3].id],
    )
    with ask_execution_policy(policy()):
        result = await agent.update_design_brief({"change_positions": [2]})
    assert result.content["updated"]
    assert result.content["candidate_probe"]["position_sets"] == [[1, 3, 4]]
    assert not agent._checked


@pytest.mark.parametrize(("question", "complete", "version", "target_date"), [
    ("室内通勤，但请查询天气再搭配。", True, DESIGNER_SCHEDULER_POLICY_VERSION, TODAY),
    ("我明天想在室内通勤。", True, DESIGNER_SCHEDULER_POLICY_VERSION, TODAY),
    ("只换裤子，其他不变。", True, DESIGNER_SCHEDULER_POLICY_VERSION, TODAY),
    ("室内通勤，搭配一套。", False, DESIGNER_SCHEDULER_POLICY_VERSION, TODAY),
    ("室内通勤，搭配一套。", True, "designer-agent-runtime/1", TODAY),
    ("室内通勤，搭配一套。", True, DESIGNER_SCHEDULER_POLICY_VERSION, date(2026, 12, 20)),
])
async def test_ambiguous_incomplete_or_old_policy_keeps_original_search_path(question, complete, version, target_date):
    agent = butler(pieces(), question, complete=complete, target_date=target_date)
    with ask_execution_policy(policy(version)):
        result = await agent.update_design_brief({})
    assert result.content["updated"] and "candidate_probe" not in result.content


async def test_no_plan_feasible_replacement_keeps_search_available():
    all_items = pieces()
    items = [all_items[index] for index in (0, 1, 3, 4, 5)]
    agent = butler(
        items, "室内只换裤子，其他保持不变。",
        current=[items[0].id, items[1].id, items[2].id],
    )
    with ask_execution_policy(policy()):
        result = await agent.update_design_brief({"change_positions": [2]})
    assert result.content["updated"] and "candidate_probe" not in result.content


@pytest.mark.parametrize("question", [
    "不是室内，请考虑实际天气", "如果室内通勤，应该怎么穿", "明天办公室内怎么穿",
    "不要室内穿搭", "Not indoors. Pick a look.", "室内外都要合适",
])
def test_indoor_scope_is_conservative(question):
    assert not explicit_indoor_design(question)

@pytest.mark.parametrize("version,expected", [
    (GROUNDED_OUTFIT_POLICY_VERSION, False),
    (RANKED_OUTFIT_POLICY_VERSION, True),
])
async def test_weekend_complete_snapshot_probe_is_versioned(version, expected):
    items = pieces()
    with ask_execution_policy(policy(version)):
        agent = butler(items, "周末在室内聚会，搭配一套。", target_date=date(2026, 12, 19))
        result = await agent.update_design_brief({"when": "2026-12-19"})
    assert result.content["updated"]
    assert ("candidate_probe" in result.content) is expected
    assert not agent._checked


def test_casual_score_is_advisory_only_when_explicitly_enabled():
    from app.application.ask.butler import _outfit_issues
    from app.common.enums import FitScene

    items = pieces()
    selected = [items[0], items[1], items[3]]
    for item, score in zip(selected, [45, 40, 40], strict=True):
        item.formality_score = score
    assert _outfit_issues(selected, TODAY, FitScene.CASUAL, None) == {"error": "too formal"}
    assert not _outfit_issues(selected, TODAY, FitScene.CASUAL, None, soft_casual=True)
    assert _outfit_issues(selected, TODAY, FitScene.FORMAL, None, soft_casual=True)
    assert _outfit_issues(selected[:2], TODAY, FitScene.CASUAL, None, soft_casual=True)
