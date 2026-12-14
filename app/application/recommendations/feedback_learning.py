"""Convert recommendation feedback events into structured learning signals (BE#67).

Pure, DB-free derivation over a list of `RecommendationEvent`-shaped objects, so
it is unit-testable and the same function serves both the ranking path (suppress
recently dismissed/disliked outfit item-sets) and the preference-memory path
(controlled WEAK updates from REPEATED feedback).

Safety rules baked in (per the issue):
- One-off feedback never becomes a durable preference — a signal must recur at
  least `durable_min_count` times in the window.
- Derived signals are fixed taxonomy TOKENS (never raw user text), so nothing
  here can smuggle user input into a prompt.
- Suppression is derived at read time (recomputed each generation) and is a
  bounded penalty, not a hard exclusion — it stays reversible.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from app.application.recommendations.designer_outcome_vocabulary import (
    LEARNABLE_CATEGORIES,
    LEARNABLE_COLORS,
    LEARNABLE_STYLE_TAGS,
    normalize_learning_token,
)
from app.common.enums import RecommendationEventType

# Canonical feedback taxonomy (issue §Feedback Taxonomy). Reason-tag keys + event
# types normalize INTO these tokens; unknown inputs are ignored.
SIGNAL_DISLIKED = "disliked"
SIGNAL_DISMISSED = "dismissed"
SIGNAL_TOO_FORMAL = "too_formal"
SIGNAL_TOO_CASUAL = "too_casual"
SIGNAL_WRONG_FIT = "wrong_fit"
SIGNAL_NOT_MY_STYLE = "not_my_style"

# Event types that mean "do not show this look again" → drive suppression.
_SUPPRESSION_EVENT_TYPES = {
    RecommendationEventType.DISLIKED.value,
    RecommendationEventType.DISMISSED.value,
}
# Positive signals on the SAME look that revoke a suppression (the user changed
# their mind). A signature is suppressed only if its most recent dislike/dismiss
# is newer than its most recent positive event.
# Only LIKED qualifies today: revocation matches on item-set signature. Today
# feedback, Ask feedback and Designer adoption carry event_metadata["item_ids"];
# SAVED/WORN events (save/wear endpoints) carry no signature, so they cannot match
# a suppressed look — including them here would be dead code.
_POSITIVE_EVENT_TYPES = {
    RecommendationEventType.LIKED.value,
}

# Reason-tag key → canonical signal. Only the self-describing reasons that map to
# a durable preference are listed; contextual reasons (too_warm/too_cold/itchy)
# are deliberately NOT here (they describe the day, not a durable preference).
_REASON_TAG_TO_SIGNAL: dict[str, str] = {
    "too_formal": SIGNAL_TOO_FORMAL,
    "too_casual": SIGNAL_TOO_CASUAL,
    "wrong_fit": SIGNAL_WRONG_FIT,
    "not_my_style": SIGNAL_NOT_MY_STYLE,
}

# Repeated durable signal → (preference_type, preference_value, polarity). Values
# are canonical tokens (never raw user text), so they are prompt-safe when #66's
# render_preferences surfaces them.
_SIGNAL_TO_PREFERENCE: dict[str, tuple[str, str, str]] = {
    SIGNAL_TOO_FORMAL: ("formality", "too_formal", "negative"),
    SIGNAL_TOO_CASUAL: ("formality", "too_casual", "negative"),
    SIGNAL_WRONG_FIT: ("fit", "wrong_fit", "negative"),
    SIGNAL_NOT_MY_STYLE: ("style", "not_my_style", "negative"),
}

DEFAULT_SUPPRESSION_DAYS = 14
DEFAULT_DURABLE_MIN_COUNT = 3

# Contextual comfort reasons ("too warm" / "too cold" on a worn look) are not
# durable preferences, but they say how this user feels a given forecast: each
# net report shifts the temperature the weather rules see by THERMAL_STEP_C,
# capped at ±THERMAL_MAX_C, so one report changes the next generation.
TOO_WARM = "too_warm"
TOO_COLD = "too_cold"
TOO_FORMAL = "too_formal"
TOO_CASUAL = "too_casual"
# Net "too casual" minus "too formal" reports, capped: < 0 = steer away from
# business-level looks, > 0 = away from very casual ones.
FORMALITY_BIAS_MAX = 2
THERMAL_STEP_C = 3.0
THERMAL_MAX_C = 6.0


class FeedbackEvent(Protocol):
    """The subset of RecommendationEvent this module reads.

    `event_metadata` is typed `Any` (not `Mapping`) so a mutable ORM `dict`
    column satisfies the protocol — mypy matches data members invariantly. The
    helpers below guard it with `isinstance(..., Mapping)`."""

    event_type: str
    event_metadata: Any
    created_at: datetime
    source: str | None


@dataclass(frozen=True)
class WeakPreference:
    preference_type: str
    preference_value: str
    polarity: str
    # Oldest supporting observation remains the correction/forget fence.
    evidence_at: datetime | None = field(default=None, compare=False)
    evidence_count: int = field(default=1, compare=False)
    last_observed_at: datetime | None = field(default=None, compare=False)
    confidence: float = field(default=0.3, compare=False)


@dataclass(frozen=True)
class ModifiedCategoryTendency:
    category: str
    conversation_count: int


@dataclass(frozen=True)
class LearningSignals:
    # Item-sets the user recently dismissed/disliked → down-rank look-alikes.
    suppressed_signatures: list[frozenset[str]] = field(default_factory=list)
    # Durable preferences derived from REPEATED feedback (one-offs excluded).
    weak_preferences: list[WeakPreference] = field(default_factory=list)
    # Added to the forecast before weather rules: > 0 = this user runs warm
    # (said "too warm"), < 0 = runs cold. 0 when there is no such feedback.
    thermal_offset_c: float = 0.0
    # < 0 after "too formal", > 0 after "too casual"; 0 without such feedback.
    formality_bias: int = 0
    # Repeated adjustment categories are flexibility cues, never negative preferences.
    modified_categories: list[ModifiedCategoryTendency] = field(default_factory=list)


def normalize_event(event_type: str, reason_tags: Iterable[str] | None) -> set[str]:
    """Normalize one event's type + reason tags into canonical signal tokens."""
    signals: set[str] = set()
    if event_type in _SUPPRESSION_EVENT_TYPES:
        signals.add(event_type)  # "disliked" / "dismissed"
    for tag in reason_tags or []:
        mapped = _REASON_TAG_TO_SIGNAL.get(str(tag).strip().lower())
        if mapped is not None:
            signals.add(mapped)
    return signals


def _signature(metadata: Mapping[str, Any] | None) -> frozenset[str] | None:
    if not isinstance(metadata, Mapping):
        return None
    raw = metadata.get("item_ids")
    if not isinstance(raw, list) or not raw:
        return None
    return frozenset(str(i) for i in raw)


def _reason_tags(metadata: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(metadata, Mapping):
        return []
    raw = metadata.get("reason_tags")
    return [str(tag) for tag in raw] if isinstance(raw, list) else []


def _designer_trait_features(raw_items: Any) -> dict[tuple[str, str], dict[str, str]]:
    """Extract only allowlisted color/style traits with item/category identity."""
    features: dict[tuple[str, str], dict[str, str]] = {}
    if not isinstance(raw_items, list):
        return features
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        item_id = item.get("item_id")
        category = item.get("category")
        if (
            not isinstance(item_id, str)
            or not item_id
            or not isinstance(category, str)
            or category not in LEARNABLE_CATEGORIES
        ):
            continue
        color = normalize_learning_token(item.get("color"))
        if color is not None and color in LEARNABLE_COLORS:
            features.setdefault(("color", color), {})[item_id] = category
        raw_tags = item.get("style_tags")
        if isinstance(raw_tags, list):
            for raw_tag in raw_tags:
                tag = normalize_learning_token(raw_tag)
                if tag is not None and tag in LEARNABLE_STYLE_TAGS:
                    features.setdefault(("style", tag), {})[item_id] = category
    return features


def _derive_designer_outcomes(
    events: Sequence[FeedbackEvent],
    *,
    now: datetime,
    cutoff: datetime,
    durable_min_count: int,
    reset_at: datetime | None,
    forgotten_before: Mapping[tuple[str, str], datetime] | None,
) -> tuple[list[WeakPreference], list[ModifiedCategoryTendency]]:
    # One final outcome per conversation/trait. Later feedback supersedes earlier
    # acceptance; repeated revisions in one conversation never inflate the count.
    observations: dict[
        tuple[str, str, str],
        tuple[datetime, str, dict[str, str]] | None,
    ] = {}
    ambiguous_at: dict[tuple[str, str, str], datetime] = {}
    modified_by_category: dict[str, set[str]] = {}
    for event in events:
        stamp = event.created_at if event.created_at is not None else now
        if stamp < cutoff or (reset_at is not None and stamp <= reset_at):
            continue
        metadata = event.event_metadata
        if not isinstance(metadata, Mapping):
            continue
        outcome = metadata.get("designer_outcome")
        conversation_id = metadata.get("conversation_id")
        if not isinstance(conversation_id, str) or not conversation_id:
            continue
        if outcome == "modified":
            if (
                event.source not in {"designer", "revision"}
                or event.event_type not in {
                    RecommendationEventType.EDITED.value,
                    RecommendationEventType.OUTFIT_SWAP_COMMITTED.value,
                }
            ):
                continue
            raw_categories = metadata.get("modified_categories")
            if isinstance(raw_categories, list):
                for category in raw_categories:
                    if isinstance(category, str) and category in LEARNABLE_CATEGORIES:
                        modified_by_category.setdefault(category, set()).add(conversation_id)
            continue
        if (
            outcome == "accepted"
            and event.event_type == RecommendationEventType.LIKED.value
            and event.source == "designer"
        ):
            polarity = "positive"
        elif (
            outcome == "liked"
            and event.event_type == RecommendationEventType.LIKED.value
            and event.source in {"ask_feedback", "outfit_feedback"}
        ):
            polarity = "positive"
        elif (
            outcome == "rejected"
            and event.event_type == RecommendationEventType.DISLIKED.value
            and event.source in {"ask_feedback", "outfit_feedback"}
        ):
            polarity = "negative"
        else:
            # A neutral rating or an ordinary swap is not trait-level evidence.
            continue
        for (preference_type, preference_value), item_categories in _designer_trait_features(
            metadata.get("item_traits")
        ).items():
            revoked = (forgotten_before or {}).get((preference_type, preference_value))
            if revoked is not None and stamp <= revoked:
                continue
            key = (conversation_id, preference_type, preference_value)
            conflict_stamp = ambiguous_at.get(key)
            if conflict_stamp is not None:
                if stamp <= conflict_stamp:
                    continue
                ambiguous_at.pop(key, None)
            previous = observations.get(key)
            if previous is None or stamp > previous[0]:
                observations[key] = (stamp, polarity, dict(item_categories))
            elif stamp == previous[0]:
                if previous[1] != polarity:
                    observations[key] = None
                    ambiguous_at[key] = stamp
                else:
                    merged = dict(previous[2])
                    merged.update(item_categories)
                    observations[key] = (stamp, polarity, merged)

    evidence: dict[tuple[str, str, str], list[tuple[datetime, dict[str, str]]]] = {}
    for (_, preference_type, preference_value), observation in observations.items():
        if observation is None:
            continue
        stamp, polarity, item_categories = observation
        evidence.setdefault((preference_type, preference_value, polarity), []).append(
            (stamp, item_categories)
        )

    candidates: dict[
        tuple[str, str], dict[str, tuple[int, datetime, datetime]]
    ] = {}
    for (preference_type, preference_value, polarity), rows in evidence.items():
        conversations = len(rows)
        item_ids = {item_id for _, items in rows for item_id in items}
        categories = {category for _, items in rows for category in items.values()}
        # Three independent sessions, two different items, and two categories
        # before generalizing a garment trait beyond the exact outfit.
        if conversations < durable_min_count or len(item_ids) < 2 or len(categories) < 2:
            continue
        evidence_at = min(stamp for stamp, _ in rows)
        last_observed_at = max(stamp for stamp, _ in rows)
        candidates.setdefault((preference_type, preference_value), {})[polarity] = (
            conversations, evidence_at, last_observed_at
        )

    weak: list[WeakPreference] = []
    for (preference_type, preference_value), polarities in candidates.items():
        positive = polarities.get("positive")
        negative = polarities.get("negative")
        if positive is not None and negative is not None:
            if abs(positive[0] - negative[0]) < 2:
                continue
            winner = "positive" if positive[0] > negative[0] else "negative"
        else:
            winner = "positive" if positive is not None else "negative"
        count, evidence_at, last_observed_at = polarities[winner]
        if count >= durable_min_count:
            # Three independent sessions start at low confidence (0.30). Each
            # additional independent session adds 0.02, capped by the existing
            # weak-source ceiling of 0.40.
            confidence = min(0.4, 0.3 + 0.02 * (count - durable_min_count))
            weak.append(WeakPreference(
                preference_type,
                preference_value,
                winner,
                evidence_at,
                evidence_count=count,
                last_observed_at=last_observed_at,
                confidence=confidence,
            ))

    tendencies = [
        ModifiedCategoryTendency(category, len(conversations))
        for category, conversations in modified_by_category.items()
        if len(conversations) >= durable_min_count
    ]
    tendencies.sort(key=lambda row: (-row.conversation_count, row.category))
    weak.sort(key=lambda row: (row.preference_type, row.preference_value, row.polarity))
    return weak, tendencies


def derive_learning_signals(
    events: Iterable[FeedbackEvent],
    *,
    now: datetime,
    suppression_days: int = DEFAULT_SUPPRESSION_DAYS,
    durable_min_count: int = DEFAULT_DURABLE_MIN_COUNT,
    reset_at: datetime | None = None,
    forgotten_before: Mapping[tuple[str, str], datetime] | None = None,
) -> LearningSignals:
    """Aggregate recent feedback events into bounded learning signals.

    `events` need not be pre-filtered; only those within `suppression_days`
    contribute. Suppression collects item-set signatures of dismissed/disliked
    outfits; weak preferences require a signal to recur `>= durable_min_count`
    times so a single interaction never becomes a durable preference. Designer
    trait evidence is conversation-deduped and requires cross-item/category support.
    Its evidence count and last observation are retained for bounded confidence/expiry;
    modified categories are flexibility cues, not negative preferences.
    """
    event_list = [
        event for event in events
        if not (isinstance(event.event_metadata, Mapping)
                and event.event_metadata.get("feedback_scope") == "response_quality")
    ]
    cutoff = now - timedelta(days=suppression_days)
    signal_counts: Counter[str] = Counter()
    evidence_times: dict[str, datetime] = {}
    last_evidence_times: dict[str, datetime] = {}
    seen_designer_reasons: set[tuple[str, str]] = set()
    thermal_net = 0
    formality_net = 0
    # Per signature, the most-recent suppression vs positive timestamps. A later
    # like/save/wear on the same look revokes an earlier dislike/dismiss.
    suppress_at: dict[frozenset[str], datetime] = {}
    positive_at: dict[frozenset[str], datetime] = {}
    # Preserve first-seen order of suppressed signatures for a stable result.
    order: list[frozenset[str]] = []

    for event in event_list:
        created = event.created_at
        if created is not None and created < cutoff:
            continue
        stamp = created if created is not None else now
        if reset_at is not None and stamp <= reset_at:
            continue
        signature = _signature(event.event_metadata)
        if signature is not None:
            if event.event_type in _SUPPRESSION_EVENT_TYPES:
                if signature not in suppress_at:
                    order.append(signature)
                suppress_at[signature] = max(suppress_at.get(signature, stamp), stamp)
            elif event.event_type in _POSITIVE_EVENT_TYPES:
                positive_at[signature] = max(positive_at.get(signature, stamp), stamp)
        metadata = event.event_metadata if isinstance(event.event_metadata, Mapping) else {}
        tags = {tag.strip().lower() for tag in _reason_tags(metadata)}
        swap_reason = metadata.get("swap_reason")
        conversation_id = metadata.get("conversation_id")
        if (
            event.event_type == RecommendationEventType.OUTFIT_SWAP_COMMITTED.value
            and event.source == "revision"
            and isinstance(swap_reason, str)
            and swap_reason in _REASON_TAG_TO_SIGNAL
            and isinstance(conversation_id, str)
            and conversation_id
        ):
            tags.add(swap_reason)
        designer_conversation_id = (
            conversation_id
            if (
                isinstance(conversation_id, str)
                and event.source in {"designer", "revision", "ask_feedback", "outfit_feedback"}
                and metadata.get("designer_outcome") in {"accepted", "liked", "rejected", "neutral", "modified"}
            )
            else None
        )
        if designer_conversation_id is not None:
            deduped_tags: set[str] = set()
            for tag in tags:
                reason_key = (designer_conversation_id, tag)
                if reason_key not in seen_designer_reasons:
                    seen_designer_reasons.add(reason_key)
                    deduped_tags.add(tag)
            tags = deduped_tags
        # A removed derived preference must not continue to influence real-time
        # formality scoring through the same old raw events.
        allowed_tags: set[str] = set()
        for tag in tags:
            signal = _REASON_TAG_TO_SIGNAL.get(tag)
            preference = _SIGNAL_TO_PREFERENCE.get(signal) if signal else None
            revoked = (forgotten_before or {}).get((preference[0], preference[1])) if preference else None
            if revoked is None or stamp > revoked:
                allowed_tags.add(tag)
        tags = allowed_tags
        thermal_net += (TOO_WARM in tags) - (TOO_COLD in tags)
        formality_net += (TOO_CASUAL in tags) - (TOO_FORMAL in tags)
        # Durable-preference counting (only the self-describing reason signals).
        signals = normalize_event(event.event_type, tags)
        for signal in signals:
            if signal in _SIGNAL_TO_PREFERENCE:
                signal_counts[signal] += 1
                evidence_times[signal] = min(evidence_times.get(signal, stamp), stamp)
                last_evidence_times[signal] = max(last_evidence_times.get(signal, stamp), stamp)

    suppressed = [
        sig
        for sig in order
        if sig not in positive_at or suppress_at[sig] > positive_at[sig]
    ]

    weak: list[WeakPreference] = []
    for signal, count in signal_counts.items():
        if count >= durable_min_count:
            ptype, pvalue, polarity = _SIGNAL_TO_PREFERENCE[signal]
            weak.append(WeakPreference(
                ptype,
                pvalue,
                polarity,
                evidence_times[signal],
                evidence_count=count,
                last_observed_at=last_evidence_times[signal],
            ))

    designer_preferences, modified_categories = _derive_designer_outcomes(
        event_list,
        now=now,
        cutoff=cutoff,
        durable_min_count=durable_min_count,
        reset_at=reset_at,
        forgotten_before=forgotten_before,
    )
    weak_by_key = {
        (preference.preference_type, preference.preference_value): preference
        for preference in weak
    }
    for designer_preference in designer_preferences:
        weak_by_key[(
            designer_preference.preference_type,
            designer_preference.preference_value,
        )] = designer_preference
    weak = sorted(
        weak_by_key.values(),
        key=lambda row: (row.preference_type, row.preference_value, row.polarity),
    )
    thermal_offset = max(-THERMAL_MAX_C, min(THERMAL_MAX_C, thermal_net * THERMAL_STEP_C))
    return LearningSignals(
        suppressed_signatures=suppressed,
        weak_preferences=weak,
        thermal_offset_c=thermal_offset,
        formality_bias=max(-FORMALITY_BIAS_MAX, min(FORMALITY_BIAS_MAX, formality_net)),
        modified_categories=modified_categories,
    )
