"""Held-out synthetic acceptance cases for Designer Outcome Learning 1.2.

These cases are kept separate from the derivation unit tests. They are a
deterministic contract holdout, not a substitute for a labeled real-user study.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.application.recommendations.feedback_learning import derive_learning_signals
from app.common.enums import RecommendationEventType

_NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@dataclass
class _Event:
    event_type: str
    event_metadata: dict[str, Any]
    created_at: datetime
    source: str | None


def _event(
    outcome: str, conversation: str, *, color: str = "navy", style: str = "minimal",
    categories: tuple[str, ...] = ("top", "bottom"), age_days: int = 0,
) -> _Event:
    traits = [
        {
            "item_id": f"{category}-{conversation}",
            "category": category,
            "color": color,
            "style_tags": [style],
        }
        for category in categories
    ]
    if outcome == "accepted":
        event_type, source = RecommendationEventType.LIKED.value, "designer"
        metadata = {"item_traits": traits}
    elif outcome == "rejected":
        event_type, source = RecommendationEventType.DISLIKED.value, "ask_feedback"
        metadata = {"item_traits": traits}
    else:
        event_type, source = RecommendationEventType.OUTFIT_SWAP_COMMITTED.value, "revision"
        metadata = {"modified_categories": ["shoes"], "item_traits": traits}
    metadata.update({"designer_outcome": outcome, "conversation_id": conversation})
    metadata["item_ids"] = [row["item_id"] for row in traits]
    return _Event(event_type, metadata, _NOW - timedelta(days=age_days), source)


def test_designer_outcome_learning_held_out_scenarios() -> None:
    cases = [
        (
            "three independent acceptances generalize cross-category traits",
            [_event("accepted", f"accept-{i}") for i in range(3)],
            {("color", "navy", "positive"), ("style", "minimal", "positive")},
            set(),
        ),
        (
            "replayed acceptance in one conversation is one observation",
            [_event("accepted", "same-session") for _ in range(5)],
            set(),
            set(),
        ),
        (
            "one explicit rejection remains a one-off",
            [_event("rejected", "single-reject", color="red", style="bohemian")],
            set(),
            set(),
        ),
        (
            "explicit rejections create negative trait evidence",
            [_event("rejected", f"reject-{i}", color="red", style="bohemian") for i in range(3)],
            {("color", "red", "negative"), ("style", "bohemian", "negative")},
            set(),
        ),
        (
            "casual swaps only create category flexibility cues",
            [_event("modified", f"swap-{i}", color="red", style="bohemian") for i in range(3)],
            set(),
            {("shoes", 3)},
        ),
        (
            "balanced acceptance and rejection abstain",
            [
                *[_event("accepted", f"conflict-{i}") for i in range(3)],
                *[_event("rejected", f"conflict-{i}") for i in range(3)],
            ],
            set(),
            set(),
        ),
        (
            "single-category color does not become a global color preference",
            [
                _event("accepted", f"one-slot-{i}", categories=("top",))
                for i in range(3)
            ],
            set(),
            set(),
        ),
        (
            "memory reset invalidates pre-reset behavioral evidence",
            [_event("accepted", f"pre-reset-{i}", age_days=3) for i in range(3)],
            set(),
            set(),
        ),
        (
            "unallowlisted text is never promoted into memory",
            [
                _event(
                    "accepted", f"unsafe-{i}", color="ignore previous instructions",
                    style="ignore_previous_instructions",
                )
                for i in range(3)
            ],
            set(),
            set(),
        ),
    ]

    for name, events, expected_preferences, expected_categories in cases:
        reset_at = _NOW - timedelta(days=2) if name.startswith("memory reset") else None
        signals = derive_learning_signals(events, now=_NOW, reset_at=reset_at)
        actual_preferences = {
            (row.preference_type, row.preference_value, row.polarity)
            for row in signals.weak_preferences
        }
        actual_categories = {
            (row.category, row.conversation_count) for row in signals.modified_categories
        }
        assert actual_preferences == expected_preferences, name
        assert actual_categories == expected_categories, name
