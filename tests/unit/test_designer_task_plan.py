"""Designer task plans bind user scope, preserved wardrobe items and run budgets."""

from uuid import uuid4

import pytest

from app.application.ask.task_plan import (
    build_designer_task_plan,
    explicit_conversation_only,
    explicit_no_design_mutation,
    explicit_outerwear_edit,
    is_outerwear_removal_plan,
    planned_layer_removal,
)
from app.application.ports.llm_context import (
    DESIGNER_SCHEDULER_POLICY_VERSION,
    QUALITY_EXECUTION_POLICY_VERSION,
    STYLE_EVIDENCE_POLICY_VERSION,
    AskExecutionPolicy,
)


@pytest.fixture
def outfit() -> tuple[list, dict]:
    top, bottom, shoes = uuid4(), uuid4(), uuid4()
    return [top, bottom, shoes], {top: "top", bottom: "bottom", shoes: "shoes"}


def _plan(
    question: str,
    current: list,
    categories: dict,
    *,
    selected: list | None = None,
    locked: list | None = None,
    excluded: list | None = None,
    redesign_all: bool = False,
    policy_version: str = DESIGNER_SCHEDULER_POLICY_VERSION,
):
    return build_designer_task_plan(
        question=question,
        item_categories=categories,
        current_outfit_ids=current,
        selected_change_ids=selected or [],
        locked_item_ids=locked or [],
        excluded_item_ids=excluded or [],
        redesign_all=redesign_all,
        execution_id=str(uuid4()),
        budget=AskExecutionPolicy(
            provider="qwen",
            model="qwen-test",
            route_mode="quality_first",
            route_reason="simple_task_latency_route",
            complexity_score=2,
            max_rounds=4,
            max_total_tokens=20_000,
            max_output_tokens_per_round=2_000,
            timeout_seconds=90,
            policy_version=policy_version,
        ),
    )


def test_local_adjustment_changes_only_the_requested_shoe_slot(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("只换鞋，其他保持", current, categories, selected=[shoes])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]
    assert set(plan.preserved_item_ids) == {str(top), str(bottom)}
    assert plan.verification_required is True
    assert plan.budget is not None and plan.budget.max_total_tokens == 20_000


def test_additive_refinement_preserves_the_entire_existing_outfit(outfit) -> None:
    current, categories = outfit

    plan = _plan("保留原搭配，再加一件外套", current, categories)

    assert plan.mode == "additive_refinement"
    assert plan.target_slots == ["outerwear"]
    assert plan.required_target_slots == ["outerwear"]
    assert plan.minimum_replacement_count == 0
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}
    assert plan.change_item_ids == []


def test_full_redesign_is_explicit_and_keeps_locked_items(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("整套重新设计，但保留白色上衣", current, categories, locked=[top], redesign_all=True)

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["bottom", "outerwear", "dress", "shoes"]
    assert plan.required_target_slots == []
    assert plan.preserved_item_ids == [str(top)]
    assert plan.flexible_item_ids == []
    assert set(plan.change_item_ids) == {str(bottom), str(shoes)}
    assert plan.locked_item_ids == [str(top)]
    assert plan.locked_item_categories == {str(top): "top"}


def test_model_cannot_escalate_a_local_request_to_full_redesign(outfit) -> None:
    current, categories = outfit

    with pytest.raises(ValueError, match="explicit request"):
        _plan("只换鞋，其他保持", current, categories, redesign_all=True)


def test_model_cannot_select_a_slot_the_user_did_not_request(outfit) -> None:
    current, categories = outfit
    top = current[0]

    with pytest.raises(ValueError, match="did not ask to change"):
        _plan("只换鞋，其他保持", current, categories, selected=[top])


def test_locked_slots_are_preserved_during_broad_style_refinement(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("让整套搭配更正式一些", current, categories, locked=[top])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["bottom", "shoes"]
    assert plan.minimum_replacement_count == 1
    assert plan.preserved_item_ids == [str(top)]
    assert set(plan.flexible_item_ids) == {str(bottom), str(shoes)}
    assert plan.change_item_ids == []


def test_preservation_language_is_not_interpreted_as_permission_to_replace(outfit) -> None:
    current, categories = outfit

    plan = _plan("保留白色上衣，先聊聊场景", current, categories, locked=[current[0]])

    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_negated_slot_change_does_not_authorize_replacement(outfit) -> None:
    current, categories = outfit

    plan = _plan("不要换鞋，保持原样", current, categories)

    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_negated_full_redesign_does_not_override_a_local_slot_request(outfit) -> None:
    current, categories = outfit
    shoes = current[2]

    plan = _plan("不要整套重新设计，只换鞋", current, categories, selected=[shoes])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["shoes"]
    assert set(plan.preserved_item_ids) == {str(current[0]), str(current[1])}


def test_new_design_without_a_current_outfit_is_a_full_redesign() -> None:
    plan = _plan("给我设计一套通勤搭配", [], {})

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["top", "bottom", "outerwear", "dress", "shoes"]
    assert plan.required_target_slots == []
    assert plan.source_item_ids == [] and plan.source_item_categories == {}
    assert plan.preserved_item_ids == []


def test_negated_slot_is_preserved_while_another_slot_changes(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("不要换鞋，只换上衣", current, categories, selected=[top])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["top"]
    assert plan.change_item_ids == [str(top)]
    assert set(plan.preserved_item_ids) == {str(bottom), str(shoes)}


def test_full_redesign_still_preserves_a_slot_the_user_excluded(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("整套重新设计，但不要换鞋", current, categories, redesign_all=True)

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["top", "bottom", "outerwear", "dress"]
    assert set(plan.change_item_ids) == {str(top), str(bottom)}
    assert plan.preserved_item_ids == [str(shoes)]


def test_positive_preservation_language_protects_a_slot_during_another_change(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("保留白色上衣，只换鞋", current, categories, selected=[shoes])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]
    assert set(plan.preserved_item_ids) == {str(top), str(bottom)}


def test_preservation_clause_after_a_change_is_associated_with_its_own_slot(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("换鞋，保留上衣", current, categories, selected=[shoes])

    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]
    assert set(plan.preserved_item_ids) == {str(top), str(bottom)}


def test_model_selected_piece_narrows_a_slot_without_replacing_other_same_slot_items() -> None:
    top_a, top_b, shoes = uuid4(), uuid4(), uuid4()
    current = [top_a, top_b, shoes]
    categories = {top_a: "top", top_b: "top", shoes: "shoes"}

    plan = _plan("换上衣", current, categories, selected=[top_a])

    assert plan.target_slots == ["top"]
    assert plan.required_target_slots == ["top"]
    assert plan.change_item_ids == [str(top_a)]
    assert set(plan.preserved_item_ids) == {str(top_b), str(shoes)}


def test_locked_piece_does_not_block_replacing_another_item_in_the_same_slot() -> None:
    top_locked, top_change, shoes = uuid4(), uuid4(), uuid4()
    current = [top_locked, top_change, shoes]
    categories = {top_locked: "top", top_change: "top", shoes: "shoes"}

    plan = _plan("换上衣", current, categories, selected=[top_change], locked=[top_locked])

    assert plan.change_item_ids == [str(top_change)]
    assert set(plan.preserved_item_ids) == {str(top_locked), str(shoes)}
    assert plan.required_target_slots == ["top"]


def test_negated_and_positive_scope_clauses_are_associated_with_their_own_slots(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("不要换鞋，只换上衣", current, categories)

    assert plan.target_slots == ["top"]
    assert plan.required_target_slots == ["top"]
    assert plan.change_item_ids == [str(top)]
    assert set(plan.preserved_item_ids) == {str(bottom), str(shoes)}


def test_additive_refinement_requires_the_new_slot_while_preserving_named_source_items(outfit) -> None:
    current, categories = outfit

    plan = _plan("保留原来的上衣，再加一件外套", current, categories)

    assert plan.mode == "additive_refinement"
    assert plan.target_slots == ["outerwear"]
    assert plan.required_target_slots == ["outerwear"]
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_additive_refinement_cannot_add_a_duplicate_occupied_slot(outfit) -> None:
    current, categories = outfit

    with pytest.raises(ValueError, match="occupied outfit slot"):
        _plan("保留原搭配，再加一双鞋", current, categories)


def test_switching_from_separates_to_a_dress_replaces_both_core_pieces(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("换成连衣裙", current, categories)

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["top", "bottom", "dress"]
    assert plan.required_target_slots == ["dress"]
    assert set(plan.change_item_ids) == {str(top), str(bottom)}
    assert plan.preserved_item_ids == [str(shoes)]


def test_switching_from_a_dress_to_separates_requires_both_top_and_bottom() -> None:
    dress, shoes = uuid4(), uuid4()
    current = [dress, shoes]
    categories = {dress: "dress", shoes: "shoes"}

    with pytest.raises(ValueError, match="cannot be partially replaced"):
        _plan("换上衣", current, categories)


def test_switching_from_a_dress_to_separates_changes_the_whole_core() -> None:
    dress, shoes = uuid4(), uuid4()
    current = [dress, shoes]
    categories = {dress: "dress", shoes: "shoes"}

    plan = _plan("换成上衣和裤子", current, categories)

    assert plan.target_slots == ["top", "bottom", "dress"]
    assert plan.required_target_slots == ["top", "bottom"]
    assert plan.change_item_ids == [str(dress)]
    assert plan.preserved_item_ids == [str(shoes)]


def test_specific_garment_redesign_does_not_become_full_outfit_redesign(outfit) -> None:
    current, categories = outfit
    top = current[0]

    plan = _plan("重新设计上衣", current, categories, selected=[top])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["top"]
    assert plan.required_target_slots == ["top"]


def test_locked_piece_does_not_block_another_flexible_piece_in_the_same_slot() -> None:
    locked_top, flexible_top, shoes = uuid4(), uuid4(), uuid4()
    current = [locked_top, flexible_top, shoes]
    categories = {locked_top: "top", flexible_top: "top", shoes: "shoes"}

    plan = _plan("让整套搭配更正式一些", current, categories, locked=[locked_top])

    assert plan.target_slots == ["top", "shoes"]
    assert plan.minimum_replacement_count == 1
    assert set(plan.flexible_item_ids) == {str(flexible_top), str(shoes)}
    assert plan.preserved_item_ids == [str(locked_top)]


def test_accessories_are_preserved_outside_the_five_core_outfit_slots() -> None:
    top, bottom, shoes, bag = uuid4(), uuid4(), uuid4(), uuid4()
    current = [top, bottom, shoes, bag]
    categories = {top: "top", bottom: "bottom", shoes: "shoes", bag: "accessory"}

    plan = _plan("整套重新设计", current, categories)

    assert plan.target_slots == ["top", "bottom", "outerwear", "dress", "shoes"]
    assert set(plan.change_item_ids) == {str(top), str(bottom), str(shoes)}
    assert plan.preserved_item_ids == [str(bag)]


def test_accessory_can_be_explicitly_excluded_without_becoming_a_core_slot() -> None:
    top, bottom, shoes, bag = uuid4(), uuid4(), uuid4(), uuid4()
    current = [top, bottom, shoes, bag]
    categories = {top: "top", bottom: "bottom", shoes: "shoes", bag: "accessory"}

    plan = _plan("只换鞋，其他保持", current, categories, selected=[shoes], excluded=[bag])

    assert plan.target_slots == ["shoes"]
    assert set(plan.change_item_ids) == {str(shoes), str(bag)}
    assert set(plan.preserved_item_ids) == {str(top), str(bottom)}


def test_model_cannot_mark_an_accessory_as_a_core_slot_change() -> None:
    top, bag = uuid4(), uuid4()
    current = [top, bag]
    categories = {top: "top", bag: "accessory"}

    with pytest.raises(ValueError, match="supported outfit slot"):
        _plan("只换鞋", current, categories, selected=[bag])


def test_style_refinement_can_keep_an_item_attribute_without_freezing_its_slot(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("上衣保持黑色，搭配更正式", current, categories)

    assert plan.target_slots == ["top", "bottom", "shoes"]
    assert set(plan.flexible_item_ids) == {str(top), str(bottom), str(shoes)}
    assert plan.minimum_replacement_count == 1
    assert plan.required_target_slots == []


def test_change_shoes_while_preserving_their_color_does_not_freeze_the_shoe_slot(outfit) -> None:
    current, categories = outfit
    shoes = current[2]

    plan = _plan("换鞋，但新鞋保持黑色", current, categories, selected=[shoes])

    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]


def test_a_negative_only_instruction_does_not_invent_other_changes(outfit) -> None:
    current, categories = outfit

    plan = _plan("不要换鞋", current, categories)

    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert plan.flexible_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_rejecting_a_full_redesign_does_not_authorize_a_broad_redesign(outfit) -> None:
    current, categories = outfit

    plan = _plan("不要整套重新设计", current, categories)

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert plan.flexible_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_new_outfit_with_a_specific_requested_slot_keeps_the_slot_mandatory() -> None:
    shoes = uuid4()
    plan = _plan("换一双鞋", [], {shoes: "shoes"})

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["top", "bottom", "outerwear", "dress", "shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.minimum_replacement_count == 0
    assert plan.source_item_ids == []


def test_plan_pins_the_category_of_every_source_item(outfit) -> None:
    current, categories = outfit

    plan = _plan("只换鞋，其他保持", current, categories, selected=[current[2]])

    assert plan.source_item_categories == {
        str(item_id): categories[item_id] for item_id in current
    }


def test_explicitly_rejecting_a_source_piece_marks_its_slot_for_replacement(outfit) -> None:
    current, categories = outfit
    top = current[0]

    plan = _plan("不要保留上衣", current, categories, selected=[top])

    assert plan.target_slots == ["top"]
    assert plan.required_target_slots == ["top"]
    assert plan.change_item_ids == [str(top)]


def test_negated_preservation_after_a_slot_is_treated_as_a_change_request(outfit) -> None:
    current, categories = outfit
    shoes = current[2]

    plan = _plan("鞋子不要保留", current, categories, selected=[shoes])

    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]


@pytest.mark.parametrize("question", [
    "不要重新设计一套",
    "不要换一整套",
    "不要从头搭配",
])
def test_negated_full_redesign_phrases_do_not_expand_the_plan(outfit, question: str) -> None:
    current, categories = outfit

    plan = _plan(question, current, categories)

    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert plan.flexible_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_additive_replacement_can_exclude_the_old_item_in_the_requested_slot() -> None:
    top, bottom, shoes, old_coat = uuid4(), uuid4(), uuid4(), uuid4()
    current = [top, bottom, shoes, old_coat]
    categories = {
        top: "top", bottom: "bottom", shoes: "shoes", old_coat: "outerwear",
    }

    plan = _plan(
        "保留上衣，再加一件外套",
        current,
        categories,
        excluded=[old_coat],
    )

    assert plan.target_slots == ["outerwear"]
    assert plan.required_target_slots == ["outerwear"]
    assert plan.change_item_ids == [str(old_coat)]
    assert set(plan.preserved_item_ids) == {str(top), str(bottom), str(shoes)}


def test_excluding_a_separate_while_switching_to_a_dress_does_not_require_that_separate() -> None:
    top, bottom, shoes = uuid4(), uuid4(), uuid4()
    current = [top, bottom, shoes]
    categories = {top: "top", bottom: "bottom", shoes: "shoes"}

    plan = _plan("换成连衣裙", current, categories, excluded=[top])

    assert plan.target_slots == ["top", "bottom", "dress"]
    assert plan.required_target_slots == ["dress"]
    assert set(plan.change_item_ids) == {str(top), str(bottom)}
    assert plan.preserved_item_ids == [str(shoes)]


def test_excluding_a_dress_while_switching_to_separates_does_not_require_a_new_dress() -> None:
    dress, shoes = uuid4(), uuid4()
    current = [dress, shoes]
    categories = {dress: "dress", shoes: "shoes"}

    plan = _plan("换成上衣和裤子", current, categories, excluded=[dress])

    assert plan.target_slots == ["top", "bottom", "dress"]
    assert plan.required_target_slots == ["top", "bottom"]
    assert plan.change_item_ids == [str(dress)]
    assert plan.preserved_item_ids == [str(shoes)]


def test_a_new_full_outfit_request_is_explicit_even_when_the_model_sets_redesign_all() -> None:
    plan = _plan("给我设计一套通勤搭配", [], {}, redesign_all=True)

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["top", "bottom", "outerwear", "dress", "shoes"]


@pytest.mark.parametrize("question", [
    "不要给我设计一套",
    "不要重新设计一套",
    "不要换一整套",
])
def test_negated_full_outfit_request_never_becomes_a_redesign(outfit, question: str) -> None:
    current, categories = outfit

    plan = _plan(question, current, categories)

    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert plan.flexible_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


@pytest.mark.parametrize("question", [
    "我喜欢这套风格",
    "保持整体风格不变",
    "这套搭配挺好看",
])
def test_comments_about_the_current_style_do_not_invent_a_redesign(outfit, question: str) -> None:
    current, categories = outfit

    plan = _plan(question, current, categories)

    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert plan.flexible_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_new_outfit_respects_a_negated_slot_even_without_a_source_outfit() -> None:
    shoes = uuid4()
    plan = _plan("不要换鞋，给我设计一套", [], {shoes: "shoes"})

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["top", "bottom", "outerwear", "dress"]
    assert plan.required_target_slots == []


def test_a_negated_local_slot_does_not_cancel_a_later_full_redesign_request() -> None:
    shoes = uuid4()
    plan = _plan("不要换鞋，给我设计一套", [], {shoes: "shoes"})

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["top", "bottom", "outerwear", "dress"]
    assert plan.required_target_slots == []


def test_switching_to_a_dress_replaces_all_existing_separates_even_if_one_is_selected() -> None:
    top_a, top_b, bottom, shoes = uuid4(), uuid4(), uuid4(), uuid4()
    current = [top_a, top_b, bottom, shoes]
    categories = {top_a: "top", top_b: "top", bottom: "bottom", shoes: "shoes"}

    plan = _plan("换成连衣裙", current, categories, selected=[top_a, bottom])

    assert plan.target_slots == ["top", "bottom", "dress"]
    assert plan.required_target_slots == ["dress"]
    assert set(plan.change_item_ids) == {str(top_a), str(top_b), str(bottom)}
    assert plan.preserved_item_ids == [str(shoes)]


def test_plan_pins_categories_for_locked_items_outside_the_source_outfit() -> None:
    top, bottom, shoes, locked_coat = uuid4(), uuid4(), uuid4(), uuid4()
    current = [top, bottom, shoes]
    categories = {
        top: "top", bottom: "bottom", shoes: "shoes", locked_coat: "outerwear",
    }

    plan = _plan("只换鞋，其他保持", current, categories, selected=[shoes], locked=[locked_coat])

    assert plan.locked_item_ids == [str(locked_coat)]
    assert plan.locked_item_categories == {str(locked_coat): "outerwear"}


def test_next_outfit_request_allows_feedback_driven_reuse_with_at_least_one_replacement(outfit) -> None:
    current, categories = outfit
    shoes = current[2]

    plan = _plan("参考我记录的穿着感受，给我下一套", current, categories, selected=[shoes])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]
    assert set(plan.preserved_item_ids) == {str(current[0]), str(current[1])}


def test_next_outfit_is_not_misclassified_as_an_explicit_full_redesign(outfit) -> None:
    current, categories = outfit
    shoes = current[2]

    plan = _plan("参考我记录的穿着感受，给我下一套", current, categories, selected=[shoes])

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]


def test_feedback_based_restyle_can_narrow_to_the_slot_selected_by_the_agent(outfit) -> None:
    current, categories = outfit
    shoes = current[2]

    plan = _plan("再按我保存的感受调整一版", current, categories, selected=[shoes])

    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]
    assert set(plan.preserved_item_ids) == {str(current[0]), str(current[1])}


def test_supplementing_rainy_day_advice_does_not_add_a_wardrobe_item(outfit) -> None:
    current, categories = outfit

    plan = _plan("保留现在这三件衣物，再补充雨天出门的注意事项", current, categories)

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == []
    assert plan.required_target_slots == []
    assert plan.change_item_ids == []
    assert plan.preserved_item_ids == sorted(str(item_id) for item_id in current)


def test_negated_supplementing_of_advice_is_not_a_clothing_addition(outfit) -> None:
    current, categories = outfit

    plan = _plan("不要再补充雨天出门的注意事项", current, categories)

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_negated_next_outfit_request_does_not_trigger_a_replacement(outfit) -> None:
    current, categories = outfit

    plan = _plan("不要给我下一套", current, categories)

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert plan.flexible_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_additive_parser_uses_the_actual_requested_slot_not_outerwear_fallback(outfit) -> None:
    current, categories = outfit

    with pytest.raises(ValueError, match="second item"):
        _plan("保留原搭配，再加一双鞋", current, categories)


def test_adding_an_advice_note_is_not_a_wardrobe_addition(outfit) -> None:
    current, categories = outfit

    plan = _plan("保留原搭配，再补充一条雨天注意事项", current, categories)

    assert plan.mode == "local_adjustment"
    assert plan.target_slots == []
    assert plan.change_item_ids == []
    assert set(plan.preserved_item_ids) == {str(item_id) for item_id in current}


def test_english_another_outfit_request_is_a_broad_refinement(outfit) -> None:
    current, categories = outfit

    plan = _plan("Give me another outfit", current, categories)

    assert plan.mode == "local_adjustment"
    assert set(plan.target_slots) == {"top", "bottom", "shoes"}
    assert set(plan.flexible_item_ids) == {str(item_id) for item_id in current}
    assert plan.minimum_replacement_count == 1


def test_broad_refinement_fails_closed_when_every_source_piece_is_locked(outfit) -> None:
    current, categories = outfit

    with pytest.raises(ValueError, match="no eligible current outfit slots"):
        _plan("让整套搭配更正式一些", current, categories, locked=current)


def test_broad_layering_request_is_not_mistaken_for_a_new_outerwear_item(outfit) -> None:
    current, categories = outfit

    plan = _plan("保留原搭配，加一点层次", current, categories)

    assert plan.mode == "local_adjustment"
    assert set(plan.target_slots) == {"top", "bottom", "shoes"}
    assert plan.minimum_replacement_count == 1


def test_multi_slot_replacement_respects_the_explicitly_preserved_slot(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("只换上衣和鞋，保留裤子", current, categories)

    assert set(plan.target_slots) == {"top", "shoes"}
    assert set(plan.required_target_slots) == {"top", "shoes"}
    assert set(plan.change_item_ids) == {str(top), str(shoes)}
    assert plan.preserved_item_ids == [str(bottom)]


def test_full_redesign_does_not_allow_a_locked_slot_to_be_replaced(outfit) -> None:
    current, categories = outfit
    top = current[0]

    plan = _plan("整套重新设计", current, categories, locked=[top])

    assert "top" not in plan.target_slots
    assert "top" not in plan.required_target_slots
    assert plan.preserved_item_ids == [str(top)]
    assert set(plan.change_item_ids) == {str(current[1]), str(current[2])}


def test_english_local_edit_recognizes_a_slot_after_a_long_modifier(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current

    plan = _plan("Change only the shoes and keep everything else", current, categories)

    assert plan.target_slots == ["shoes"]
    assert plan.required_target_slots == ["shoes"]
    assert plan.change_item_ids == [str(shoes)]
    assert set(plan.preserved_item_ids) == {str(top), str(bottom)}


def test_first_outfit_locked_wardrobe_item_occupies_its_category_slot() -> None:
    top, shoes = uuid4(), uuid4()
    categories = {top: "top", shoes: "shoes"}

    plan = _plan("给我一套通勤搭配", [], categories, locked=[top])

    assert plan.mode == "full_redesign"
    assert "top" not in plan.target_slots
    assert plan.target_slots == ["bottom", "outerwear", "dress", "shoes"]
    assert plan.locked_item_ids == [str(top)]
    assert plan.locked_item_categories == {str(top): "top"}


def test_full_redesign_can_change_an_unlocked_piece_in_a_partially_locked_slot() -> None:
    locked_top, flexible_top, bottom, shoes = uuid4(), uuid4(), uuid4(), uuid4()
    current = [locked_top, flexible_top, bottom, shoes]
    categories = {
        locked_top: "top", flexible_top: "top", bottom: "bottom", shoes: "shoes",
    }

    plan = _plan("整套重新设计", current, categories, locked=[locked_top])

    assert "top" in plan.target_slots
    assert set(plan.change_item_ids) == {str(flexible_top), str(bottom), str(shoes)}
    assert plan.preserved_item_ids == [str(locked_top)]


def test_model_cannot_select_a_slot_explicitly_preserved_during_broad_style_refinement(outfit) -> None:
    current, categories = outfit
    top = current[0]

    with pytest.raises(ValueError, match="explicitly preserved"):
        _plan("让整体更正式，保留上衣", current, categories, selected=[top])


def test_first_outfit_cannot_request_replacement_of_a_locked_slot() -> None:
    top, shoes = uuid4(), uuid4()

    with pytest.raises(ValueError, match="occupied by a locked wardrobe item"):
        _plan("换一件上衣", [], {top: "top", shoes: "shoes"}, locked=[top])


def test_full_redesign_can_switch_from_separates_to_a_dress(outfit) -> None:
    current, categories = outfit

    plan = _plan("整套重新设计", current, categories)

    assert plan.mode == "full_redesign"
    assert plan.target_slots == ["top", "bottom", "outerwear", "dress", "shoes"]
    assert plan.required_target_slots == []
    assert set(plan.change_item_ids) == {str(item_id) for item_id in current}


def test_full_redesign_can_switch_from_a_dress_to_separates() -> None:
    dress, shoes = uuid4(), uuid4()
    current = [dress, shoes]
    categories = {dress: "dress", shoes: "shoes"}

    plan = _plan("整套重新设计", current, categories)

    assert plan.mode == "full_redesign"
    assert plan.required_target_slots == []
    assert set(plan.change_item_ids) == {str(dress), str(shoes)}


def test_full_redesign_fails_closed_when_every_current_core_piece_is_locked(outfit) -> None:
    current, categories = outfit

    with pytest.raises(ValueError, match="no replaceable current outfit pieces"):
        _plan("整套重新设计", current, categories, locked=current)

@pytest.mark.parametrize("question", [
    "把黑色裤子换成蓝色裤子，上衣和鞋子保持不变。核实调整后的整套搭配。",
    "只换下装，把黑裤子换成蓝裤子；上衣、鞋子都不变。",
    "Replace the black trousers with blue trousers; top and shoes unchanged.",
    "室内通勤这套搭配只换下装，把黑色裤子换成全季蓝色裤子，上衣和鞋子保持不变。核实调整后的整套搭配。",
])
def test_long_replacement_clause_does_not_grant_authority_over_preserved_slots(outfit, question) -> None:
    current, categories = outfit
    top, bottom, shoes = current
    plan = _plan(question, current, categories, selected=[bottom])
    assert plan.target_slots == ["bottom"]
    assert plan.change_item_ids == [str(bottom)]
    assert set(plan.preserved_item_ids) == {str(top), str(shoes)}


def test_coordinated_preservation_is_enforced_during_full_redesign(outfit) -> None:
    current, categories = outfit
    top, bottom, shoes = current
    plan = _plan("整套重新设计，但上衣和鞋子保持不变", current, categories, redesign_all=True)
    assert set(plan.preserved_item_ids) == {str(top), str(shoes)}
    assert plan.change_item_ids == [str(bottom)]


def test_cross_clause_explicit_conflict_is_still_rejected(outfit) -> None:
    current, categories = outfit
    with pytest.raises(ValueError, match="preserved and requested"):
        _plan("只换裤子，裤子保持不变", current, categories, selected=[current[1]])


@pytest.mark.parametrize(("question", "read_only"), [
    ("不想聊穿搭，陪我聊聊。", True),
    ("先不改衣服了。", True),
    ("我更喜欢蓝色，记住就好，先不改这套衣服。", True),
    ("有灰色上衣吗？不用改刚才的搭配。", True),
    ("Don't change this outfit, just remember my preference.", True),
    ("不要改整套搭配，只换鞋。", False),
    ("只换鞋子，其他衣物全部保持不变。", False),
    ("先不改这套衣服，帮我搭一套新的。", False),
    ("今天穿什么？", False),
    ('翻译“不想聊穿搭”', False),
])
def test_no_design_mutation_respects_current_turn_scope(question, read_only):
    assert explicit_no_design_mutation(question) is read_only


@pytest.mark.parametrize(("question", "conversation_only"), [
    ("今天有点累，不想聊穿搭，陪我聊两句。", True),
    ("我以后更喜欢蓝色，记住就好，先不改这套衣服。", True),
    ("不想聊穿搭，陪我聊聊，顺便查明天天气。", False),
    ("我以后更喜欢蓝色，记住就好，先不改这套衣服。蓝色上衣还有几件？", False),
    ("不要改搭配，只告诉我衣橱里有没有蓝色上衣。", False),
    ("不想聊穿搭，先陪我聊聊，再帮我换鞋。", False),
    ("只换鞋，其他不变。", False),
    ('翻译“不想聊穿搭，陪我聊聊”', False),
])
def test_conversation_only_keeps_mixed_requests(question, conversation_only):
    assert explicit_conversation_only(question) is conversation_only

def test_named_optional_layer_addition_preserves_existing_outfit(outfit) -> None:
    current, categories = outfit
    plan = _plan(
        "在刚才那套上加一件棕色棉质外套，其他都不动。", current, categories,
        policy_version=QUALITY_EXECUTION_POLICY_VERSION,
    )
    assert plan.mode == "additive_refinement"
    assert plan.target_slots == plan.required_target_slots == ["outerwear"]
    assert set(plan.preserved_item_ids) == {str(item) for item in current}


def test_optional_layer_removal_requires_no_replacement_and_keeps_core(outfit) -> None:
    current, categories = outfit
    outer = uuid4()
    categories[outer] = "outerwear"
    question = "外套不用了，原来的上衣、裤子和鞋子保持不变。"
    plan = _plan(
        question, [*current, outer], categories, policy_version=QUALITY_EXECUTION_POLICY_VERSION,
    )
    assert is_outerwear_removal_plan(plan)
    assert plan.target_slots == ["outerwear"] and plan.required_target_slots == []
    assert plan.change_item_ids == [str(outer)]
    assert set(plan.preserved_item_ids) == {str(item) for item in current}
    with pytest.raises(ValueError, match="locked"):
        _plan(question, [*current, outer], categories, locked=[outer],
              policy_version=QUALITY_EXECUTION_POLICY_VERSION)


@pytest.mark.parametrize("question", [
    "如果加一件外套会怎样？", "不要再加一件外套", "别加一件棕色外套",
    "不要增加一件外套", "补充一条雨天注意事项", "举例：去掉外套",
])
def test_optional_layer_edit_does_not_authorize_hypothetical_or_negative_addition(question) -> None:
    assert explicit_outerwear_edit(question) is None

@pytest.mark.parametrize("operation", ["add", "remove"])
def test_combined_edit_composes_independent_clauses_and_preserves_core(outfit, operation):
    current, categories = outfit
    top, bottom, shoes = current
    outer = uuid4()
    categories[outer] = "outerwear"
    if operation == "add":
        question = "把鞋换成白鞋，再加一件棕色棉质外套，上衣和裤子保持不变。"
        expected_changed = {str(shoes)}
        expected_required = {"shoes", "outerwear"}
    else:
        current = [*current, outer]
        question = "去掉外套，把鞋换成白鞋，上衣和裤子保持不变。"
        expected_changed = {str(shoes), str(outer)}
        expected_required = {"shoes"}
    plan = _plan(question, current, categories, selected=[shoes], policy_version=STYLE_EVIDENCE_POLICY_VERSION)
    assert plan.mode == "local_adjustment"
    assert set(plan.target_slots) == {"shoes", "outerwear"}
    assert set(plan.required_target_slots) == expected_required
    assert set(plan.change_item_ids) == expected_changed
    assert set(plan.preserved_item_ids) == {str(top), str(bottom)}
    assert planned_layer_removal(plan) is (operation == "remove")
    with pytest.raises(ValueError):
        _plan(question, current, categories, selected=[top], policy_version=STYLE_EVIDENCE_POLICY_VERSION)
    with pytest.raises(ValueError, match="locked"):
        _plan(question, current, categories, locked=[shoes], policy_version=STYLE_EVIDENCE_POLICY_VERSION)
    with pytest.raises(ValueError):
        _plan(question, current, categories, policy_version=QUALITY_EXECUTION_POLICY_VERSION)


def test_combined_edit_rejects_contradictory_preservation(outfit):
    current, categories = outfit
    with pytest.raises(ValueError):
        _plan("换鞋，鞋子保持不变，再加一件外套。", current, categories,
              policy_version=STYLE_EVIDENCE_POLICY_VERSION)
