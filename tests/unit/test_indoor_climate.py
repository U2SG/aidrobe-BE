"""BE#82 — indoor-climate inference + its ranking/reason effects (pure, no DB)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.application.recommendations.engine import EngineItem, RecommendationEngine
from app.application.recommendations.indoor_climate import (
    INDOOR_COLD,
    INDOOR_WARM,
    IndoorClimateSignal,
    infer_indoor_climate,
)
from app.application.recommendations.reasoning import build_reasoning
from app.common.enums import Category, RecommendationEventType

_NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)


def _mismatch(
    reason: str,
    *,
    days_ago: int = 0,
    signal_strength: str | None = "medium",
    recommendation_id: str | None = None,
    temperature_c: float | None = None,
) -> SimpleNamespace:
    if temperature_c is None:
        temperature_c = 25.0 if reason == "too_cold" else 5.0
    signal = "indoor_cold" if reason == "too_cold" else "indoor_warm"
    return SimpleNamespace(
        event_type=RecommendationEventType.TEMPERATURE_MISMATCH_REPORTED.value,
        event_metadata={"reason": reason, "temperatureC": temperature_c, "signal": signal},
        signal_strength=signal_strength,
        source="event_api",
        recommendation_id=recommendation_id or str(uuid4()),
        created_at=_NOW - timedelta(days=days_ago),
    )


def _feedback_event(
    reason_tags: list[str],
    *,
    recommendation_id: str,
    days_ago: int = 0,
    temperature_c: float | None = 25.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        event_type=RecommendationEventType.DISLIKED.value,
        event_metadata={"reason_tags": reason_tags, "temperature_c": temperature_c},
        signal_strength=None,
        source="outfit_feedback",
        recommendation_id=recommendation_id,
        created_at=_NOW - timedelta(days=days_ago),
    )


# --- inference ---------------------------------------------------------------

def test_repeated_too_cold_infers_indoor_cold() -> None:
    events = [_mismatch("too_cold") for _ in range(3)]
    signal = infer_indoor_climate(events, None, now=_NOW)
    assert signal is not None
    assert signal.tendency == INDOOR_COLD
    assert signal.confidence == "medium"


def test_single_mismatch_does_not_overfit() -> None:
    # AC: one-off must not become a tendency.
    signal = infer_indoor_climate([_mismatch("too_cold")], None, now=_NOW)
    assert signal is None


@pytest.mark.parametrize("commute_exposure", [None, "more_outdoor"])
def test_less_outdoor_lowers_the_bar_to_two(commute_exposure: str | None) -> None:
    events = [_mismatch("too_warm"), _mismatch("too_warm")]
    # Default / more_outdoor needs 3 → no signal.
    assert infer_indoor_climate(events, commute_exposure, now=_NOW) is None
    # less_outdoor is indoor-dominant → 2 is enough.
    signal = infer_indoor_climate(events, "less_outdoor", now=_NOW)
    assert signal is not None
    assert signal.tendency == INDOOR_WARM


@pytest.mark.parametrize("signal_strength", ["weak", None, "unknown"])
def test_non_explicit_signal_strengths_ignored(signal_strength: str | None) -> None:
    # Confidence-gating fails closed for weak, legacy NULL, and unknown values.
    events = [_mismatch("too_cold", signal_strength=signal_strength) for _ in range(5)]
    assert infer_indoor_climate(events, "less_outdoor", now=_NOW) is None


def test_unrelated_dislike_events_are_not_temperature_evidence() -> None:
    event = SimpleNamespace(
        event_type=RecommendationEventType.DISLIKED.value,
        event_metadata={"reason_tags": ["too_cold"]},
        signal_strength="strong",
        source="event_api",
        recommendation_id="daily-1",
        created_at=_NOW,
    )
    assert infer_indoor_climate([event, event], "less_outdoor", now=_NOW) is None


def test_weak_direct_event_does_not_retract_explicit_feedback() -> None:
    events = [
        _feedback_event(["too_cold"], recommendation_id="daily-1", days_ago=2),
        _mismatch(
            "too_cold",
            days_ago=1,
            signal_strength="weak",
            recommendation_id="daily-1",
        ),
        _feedback_event(["too_cold"], recommendation_id="daily-2"),
    ]
    signal = infer_indoor_climate(events, "less_outdoor", now=_NOW)
    assert signal is not None
    assert signal.tendency == INDOOR_COLD


def test_feedback_tags_require_a_weather_contradiction() -> None:
    events = [
        _feedback_event(["too_cold"], recommendation_id="daily-1", temperature_c=21.9),
        _feedback_event(["too_cold"], recommendation_id="daily-2", temperature_c=22.0),
    ]
    assert infer_indoor_climate(events, "less_outdoor", now=_NOW) is None

    events = [
        _feedback_event(["too_cold"], recommendation_id="daily-1", temperature_c=22.0),
        _feedback_event(["too_cold"], recommendation_id="daily-2", temperature_c=25.0),
    ]
    signal = infer_indoor_climate(events, "less_outdoor", now=_NOW)
    assert signal is not None
    assert signal.tendency == INDOOR_COLD

    warm_events = [
        _feedback_event(["too_warm"], recommendation_id="daily-3", temperature_c=10.0),
        _feedback_event(["too_warm"], recommendation_id="daily-4", temperature_c=5.0),
    ]
    warm_signal = infer_indoor_climate(warm_events, "less_outdoor", now=_NOW)
    assert warm_signal is not None
    assert warm_signal.tendency == INDOOR_WARM


def test_feedback_tags_are_not_climate_evidence_without_temperature() -> None:
    events = [
        _feedback_event(["too_cold"], recommendation_id="daily-1", temperature_c=None),
        _feedback_event(["too_cold"], recommendation_id="daily-2", temperature_c=None),
    ]
    assert infer_indoor_climate(events, "less_outdoor", now=_NOW) is None


def test_latest_feedback_edit_replaces_the_previous_temperature_vote() -> None:
    events = [
        _feedback_event(["too_cold"], recommendation_id="daily-1", days_ago=2),
        _feedback_event(["too_warm"], recommendation_id="daily-1", days_ago=1, temperature_c=5.0),
        _feedback_event(["too_warm"], recommendation_id="daily-2", temperature_c=5.0),
    ]
    signal = infer_indoor_climate(events, "less_outdoor", now=_NOW)
    assert signal is not None
    assert signal.tendency == INDOOR_WARM


def test_clearing_temperature_tag_retracts_previous_vote() -> None:
    events = [
        _feedback_event(["too_cold"], recommendation_id="daily-1", days_ago=2),
        _feedback_event([], recommendation_id="daily-1"),
        _feedback_event(["too_cold"], recommendation_id="daily-2"),
    ]
    assert infer_indoor_climate(events, "less_outdoor", now=_NOW) is None


def test_repeated_feedback_for_one_recommendation_counts_once() -> None:
    events = [
        _feedback_event(["too_cold"], recommendation_id="daily-1", days_ago=3),
        _feedback_event(["too_cold"], recommendation_id="daily-1", days_ago=2),
        _feedback_event(["too_cold"], recommendation_id="daily-1"),
    ]
    assert infer_indoor_climate(events, "less_outdoor", now=_NOW) is None


def test_unattributed_temperature_events_do_not_infer() -> None:
    event = _mismatch("too_cold")
    del event.recommendation_id
    assert infer_indoor_climate([event, event, event], "less_outdoor", now=_NOW) is None


def test_mixed_noise_does_not_infer() -> None:
    # Both directions clear the default threshold, but neither has a strict
    # majority, so conflicting reports must not produce a tendency.
    events = [
        *[_mismatch("too_cold") for _ in range(3)],
        *[_mismatch("too_warm") for _ in range(3)],
    ]
    assert infer_indoor_climate(events, None, now=_NOW) is None


def test_stale_events_outside_window_ignored() -> None:
    events = [_mismatch("too_cold", days_ago=40) for _ in range(3)]
    assert infer_indoor_climate(events, "less_outdoor", now=_NOW) is None


def test_non_mismatch_events_ignored() -> None:
    events = [
        SimpleNamespace(
            event_type=RecommendationEventType.OUTFIT_IMPRESSION.value,
            event_metadata=None,
            created_at=_NOW,
        )
    ]
    assert infer_indoor_climate(events, "less_outdoor", now=_NOW) is None


# --- reason (build_reasoning) ------------------------------------------------

def _reason_kwargs(categories: list[str]) -> dict:
    return {
        "categories": categories,
        "colors": ["black"] * len(categories),
        "fit_statuses": ["unknown"] * len(categories),
        "is_fresh": False,
        "weather": None,
        "item_ids": [f"i{i}" for i in range(len(categories))],
    }


def test_reason_emitted_only_with_outerwear_and_never_labels_user() -> None:
    cats = [Category.TOP.value, Category.BOTTOM.value, Category.OUTERWEAR.value]
    reasons = build_reasoning(**_reason_kwargs(cats), indoor_climate=INDOOR_COLD)
    indoor = [r for r in reasons if r["source"] == "indoor_climate_inference"]
    assert len(indoor) == 1
    assert indoor[0]["confidence"] == "medium"
    # never expose an internal label
    assert "室内通勤" not in indoor[0]["text"]
    assert "用户" not in indoor[0]["text"]


def test_reason_absent_without_outerwear() -> None:
    cats = [Category.TOP.value, Category.BOTTOM.value]
    reasons = build_reasoning(**_reason_kwargs(cats), indoor_climate=INDOOR_COLD)
    assert not [r for r in reasons if r["source"] == "indoor_climate_inference"]


def test_reason_absent_when_no_inference() -> None:
    cats = [Category.TOP.value, Category.OUTERWEAR.value]
    reasons = build_reasoning(**_reason_kwargs(cats), indoor_climate=None)
    assert not [r for r in reasons if r["source"] == "indoor_climate_inference"]


# --- ranking bonus (engine._indoor_climate_score) ----------------------------

def _item(category: str) -> EngineItem:
    return EngineItem(item_id=category, title=category, category=category, color_main="black")


def test_ranking_bonus_prefers_removable_outer_layer() -> None:
    engine = RecommendationEngine()
    signal = IndoorClimateSignal(tendency=INDOOR_COLD)
    with_outer = [_item(Category.TOP.value), _item(Category.OUTERWEAR.value)]
    without_outer = [_item(Category.TOP.value), _item(Category.BOTTOM.value)]
    assert engine._indoor_climate_score(with_outer, signal) > 0
    assert engine._indoor_climate_score(without_outer, signal) == 0.0


def test_ranking_bonus_zero_when_flag_off() -> None:
    engine = RecommendationEngine()
    with_outer = [_item(Category.TOP.value), _item(Category.OUTERWEAR.value)]
    # None (flag off / no inference) → 0.0, byte-identical to legacy.
    assert engine._indoor_climate_score(with_outer, None) == 0.0
