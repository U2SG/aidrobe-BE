"""Run production indoor-climate inference against de-identified real samples.

This module has no database, network, or provider access. It only reads a prepared
JSONL file and calls the same pure inference function used by RecommendationGenerator.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.application.recommendations.indoor_climate import infer_indoor_climate
from evals.indoor_climate_real_world import EVALUATOR_VERSION
from evals.indoor_climate_real_world.models import EvaluationCase, EvidenceEvent

_GOLD_SOURCES = frozenset(
    {"explicit_user_confirmation", "longitudinal_user_confirmation"}
)
_LABELS = ("indoor_cold", "indoor_warm", "no_inference")
_ANCHOR = datetime(2026, 1, 31, 12, 0, tzinfo=UTC)
_WILSON_Z = 1.959963984540054


@dataclass(frozen=True)
class ReplayEvent:
    event_type: str
    event_metadata: dict[str, Any]
    signal_strength: str | None
    source: str | None
    recommendation_id: str
    created_at: datetime


def _to_replay_event(event: EvidenceEvent) -> ReplayEvent:
    metadata: dict[str, Any] = {}
    if event.event_type == "temperature_mismatch_reported":
        if event.reason is not None:
            metadata["reason"] = event.reason
        if event.temperature_c is not None:
            metadata["temperatureC"] = event.temperature_c
        if event.signal is not None:
            metadata["signal"] = event.signal
    else:
        metadata["reason_tags"] = list(event.reason_tags)
        if event.temperature_c is not None:
            metadata["temperature_c"] = event.temperature_c

    return ReplayEvent(
        event_type=event.event_type,
        event_metadata=metadata,
        signal_strength=event.signal_strength,
        source=event.source,
        recommendation_id=event.recommendation_key,
        created_at=(
            _ANCHOR
            + timedelta(seconds=event.occurred_at_offset_seconds)
            - timedelta(microseconds=event.event_order)
        ),
    )


def _wilson_interval(successes: int, trials: int) -> dict[str, float] | None:
    if trials == 0:
        return None
    proportion = successes / trials
    z_squared = _WILSON_Z**2
    denominator = 1 + z_squared / trials
    center = (proportion + z_squared / (2 * trials)) / denominator
    margin = (
        _WILSON_Z
        * ((proportion * (1 - proportion) / trials) + (z_squared / (4 * trials**2))) ** 0.5
        / denominator
    )
    return {"lower": max(0.0, center - margin), "upper": min(1.0, center + margin)}


def _class_metrics(
    expected: Sequence[str], predicted: Sequence[str], label: str
) -> dict[str, Any]:
    true_positive = sum(
        1 for actual, guess in zip(expected, predicted, strict=True)
        if actual == label and guess == label
    )
    false_positive = sum(
        1 for actual, guess in zip(expected, predicted, strict=True)
        if actual != label and guess == label
    )
    false_negative = sum(
        1 for actual, guess in zip(expected, predicted, strict=True)
        if actual == label and guess != label
    )
    precision_denominator = true_positive + false_positive
    recall_denominator = true_positive + false_negative
    precision = true_positive / precision_denominator if precision_denominator else None
    recall = true_positive / recall_denominator if recall_denominator else None
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision is not None and recall is not None and precision + recall > 0
        else None
    )
    return {
        "support": recall_denominator,
        "predicted": precision_denominator,
        "precision": precision,
        "precision_ci95_wilson": _wilson_interval(true_positive, precision_denominator),
        "recall": recall,
        "recall_ci95_wilson": _wilson_interval(true_positive, recall_denominator),
        "f1": f1,
    }


def _metrics(rows: Sequence[dict[str, str]]) -> dict[str, Any]:
    expected = [row["expected"] for row in rows]
    predicted = [row["predicted"] for row in rows]
    count = len(rows)
    correct = sum(
        1 for actual, guess in zip(expected, predicted, strict=True) if actual == guess
    )
    confusion = {
        label: {
            predicted_label: sum(
                1 for actual, guess in zip(expected, predicted, strict=True)
                if actual == label and guess == predicted_label
            )
            for predicted_label in _LABELS
        }
        for label in _LABELS
    }
    class_results = {
        label: _class_metrics(expected, predicted, label) for label in _LABELS
    }
    f1_values = [
        result["f1"] for result in class_results.values()
        if result["f1"] is not None
    ]
    return {
        "n": count,
        "accuracy": correct / count if count else None,
        "accuracy_ci95_wilson": _wilson_interval(correct, count),
        "macro_f1_observed_classes": (
            sum(f1_values) / len(f1_values) if f1_values else None
        ),
        "confusion_matrix": confusion,
        "per_class": class_results,
    }


def evaluate_cases(cases: Sequence[EvaluationCase]) -> dict[str, Any]:
    """Evaluate one anchored case per subject; annotator labels are exploratory only."""
    case_ids = [case.case_id for case in cases]
    subject_keys = [case.subject_key for case in cases]
    if len(case_ids) != len(set(case_ids)):
        raise ValueError("case_id values must be unique")
    if len(subject_keys) != len(set(subject_keys)):
        raise ValueError("provide at most one evaluation case per subject_key")

    results: list[dict[str, str]] = []
    gold_results: list[dict[str, str]] = []
    annotator_only = 0
    unlabelled = 0
    event_count = 0
    missing_temperature_count = 0
    event_type_counts: Counter[str] = Counter()
    temperature_source_counts: Counter[str] = Counter()

    for case in cases:
        replay_events = [_to_replay_event(event) for event in case.events]
        signal = infer_indoor_climate(
            replay_events,
            case.commute_exposure,
            now=_ANCHOR,
        )
        predicted = signal.tendency if signal is not None else "no_inference"
        gold_eligible = (
            case.reference_source in _GOLD_SOURCES
            and case.reference_label != "unknown"
        )
        if gold_eligible:
            expected = (
                "no_inference"
                if case.reference_label == "no_stable_indoor_bias"
                else case.reference_label
            )
        else:
            expected = "unknown"
        if case.reference_source == "annotator_only":
            annotator_only += 1
        elif not gold_eligible:
            unlabelled += 1

        row = {
            "case_id": case.case_id,
            "predicted": predicted,
            "expected": expected,
            "gold_eligible": str(gold_eligible).lower(),
            "commute_exposure": case.commute_exposure or "unset",
            "season_bucket": case.season_bucket or "unset",
            "reference_source": case.reference_source,
        }
        results.append(row)
        if gold_eligible:
            gold_results.append(row)

        for event in case.events:
            event_count += 1
            event_type_counts[event.event_type] += 1
            if event.temperature_c is None:
                missing_temperature_count += 1
            elif event.temperature_source is not None:
                temperature_source_counts[event.temperature_source] += 1

    strata: dict[str, dict[str, Any]] = {}
    for dimension in ("commute_exposure", "season_bucket"):
        groups = sorted({row[dimension] for row in gold_results})
        strata[dimension] = {
            group: _metrics([row for row in gold_results if row[dimension] == group])
            for group in groups
        }

    prediction_counts = Counter(row["predicted"] for row in results)
    gold_label_counts = Counter(row["expected"] for row in gold_results)
    return {
        "schema_version": 1,
        "evaluator_version": EVALUATOR_VERSION,
        "anchor_policy": "fixed UTC anchor; input timestamps are relative offsets only",
        "cases": len(cases),
        "unique_subjects": len(subject_keys),
        "gold_labelled_cases": len(gold_results),
        "annotator_only_cases_excluded_from_headline_metrics": annotator_only,
        "unlabelled_cases_excluded_from_headline_metrics": unlabelled,
        "event_quality": {
            "events": event_count,
            "events_missing_temperature": missing_temperature_count,
            "event_type_counts": dict(sorted(event_type_counts.items())),
            "temperature_source_counts": dict(sorted(temperature_source_counts.items())),
        },
        "prediction_counts": dict(sorted(prediction_counts.items())),
        "gold_label_counts": dict(sorted(gold_label_counts.items())),
        "metrics": _metrics(gold_results),
        "strata": strata,
        "case_results": results,
        "interpretation": (
            "Descriptive evaluation only. Medium confidence is not a probability. "
            "No release/pass threshold is applied; agree product thresholds after "
            "reviewing sample size, class coverage, and confidence intervals."
        ),
    }


def load_cases(path: Path) -> list[EvaluationCase]:
    cases: list[EvaluationCase] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                cases.append(EvaluationCase.model_validate_json(line))
            except (ValidationError, ValueError) as exc:
                raise ValueError(f"{path}:{line_number}: {exc}") from exc
    return cases


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate indoor-climate inference on de-identified JSONL cases."
    )
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--schema",
        action="store_true",
        help="print the Pydantic JSON Schema instead of evaluating a dataset",
    )
    args = parser.parse_args(argv)

    try:
        if args.schema:
            report = EvaluationCase.model_json_schema()
        else:
            if args.input is None:
                parser.error("--input is required unless --schema is used")
            report = evaluate_cases(load_cases(args.input))
        serialized = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\\n"
        if args.output is None:
            sys.stdout.write(serialized)
        else:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(serialized, encoding="utf-8")
    except (OSError, ValueError, ValidationError) as exc:
        sys.stderr.write(f"indoor-climate-eval: {exc}\\n")
        return 2
    return 0
