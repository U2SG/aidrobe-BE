"""Deterministic comparison uses known wardrobe attributes, not an overall aesthetic score."""

from copy import deepcopy
from uuid import uuid4

import pytest

from app.application.ask.outfit_comparison import compare_outfit_evidence, outfit_evidence
from app.application.durable.ask_process import EVIDENCE_ACTIVITY, public_process_event, validate_public_comparison
from app.application.durable.publication import authorize_public_event
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


def _piece(category, color, *, fit="regular", status="fits_well", style="minimal", formality=50):
    return WardrobeItem(
        id=uuid4(), user_id=uuid4(), title="private wardrobe title", category=category,
        color_main=color, fit_intent=fit, fit_status=status,
        style_tags=[style] if style else None, formality_score=formality,
    )


def test_comparison_explains_tradeoffs_without_a_fake_winner():
    shared = [_piece("bottom", "green"), _piece("shoes", "black")]
    selected = [_piece("top", "white", fit="straight", formality=40), *shared]
    other = [_piece("top", "red", fit="slim", status="tight", style="streetwear", formality=80), *shared]
    prefs = {
        "positive": [{"type": "color", "value": "white", "confidence": 0.9}],
        "negative": [{"type": "color", "value": "red", "confidence": 0.8}],
    }
    left = outfit_evidence(selected, desired_styles={"minimal"}, preferences=prefs)
    right = outfit_evidence(other, desired_styles={"minimal"}, preferences=prefs)
    comparison = compare_outfit_evidence(left, right, stage="selected_comparison")
    assert comparison is not None
    assert comparison["changes"] == [{
        "slot": "top", "first_color": "white", "second_color": "red",
        "first_fit": "straight", "second_fit": "slim",
    }]
    assert {axis["axis"]: axis["direction"] for axis in comparison["dimensions"]} == {
        "color_rule": "first", "target_style": "first", "avoid_preferences": "first",
        "preferred_attributes": "first", "fit_confirmation": "first", "formality": "second",
    }
    assert compare_outfit_evidence(left, left, stage="candidate_comparison") is None
    authorize_public_event(public_process_event("run", EVIDENCE_ACTIVITY, comparison))


def test_unknown_attributes_do_not_become_a_score_or_private_payload():
    first = [_piece("top", "PRIVATE_COLOR", fit="PRIVATE_FIT", status="unknown", style=None, formality=None)]
    second = [_piece("top", "blue", status="unknown", style=None, formality=None)]
    a = outfit_evidence(first, desired_styles={"minimal"}, preferences={})
    b = outfit_evidence(second, desired_styles={"minimal"}, preferences={})
    comparison = compare_outfit_evidence(a, b, stage="candidate_comparison")
    assert comparison is not None
    assert comparison["dimensions"] == []
    assert comparison["changes"][0]["first_color"] == "unknown"
    assert comparison["changes"][0]["first_fit"] == "unknown"
    assert "PRIVATE" not in str(comparison)
    assert "private wardrobe title" not in str(comparison)


def test_public_comparison_schema_rejects_raw_fields_and_unknown_vocabulary():
    good = {
        "stage": "selected_comparison",
        "changes": [{
            "slot": "top", "first_color": "white", "second_color": "red",
            "first_fit": "straight", "second_fit": "slim",
        }],
        "dimensions": [{"axis": "formality", "direction": "second"}],
    }
    validate_public_comparison(good)
    malformed = [
        {**good, "reasoning": "private"},
        {**good, "dimensions": [{"axis": "beauty_score", "direction": "first"}]},
        {**good, "dimensions": [{"axis": "color_rule", "direction": "winner"}]},
        {**good, "dimensions": good["dimensions"] * 2},
        {**good, "changes": good["changes"] * 2},
        {**good, "changes": [{**good["changes"][0], "item_id": str(uuid4())}]},
        {**good, "changes": [{**good["changes"][0], "first_color": "private title"}]},
        {**good, "changes": [{**good["changes"][0], "first_color": "absent"}]},
    ]
    for invalid in malformed:
        with pytest.raises(ValueError):
            validate_public_comparison(deepcopy(invalid))
