from __future__ import annotations

import pytest
from pydantic import ValidationError

from evals.indoor_climate_real_world.models import EvaluationCase
from evals.indoor_climate_real_world.runner import evaluate_cases

_HMAC_A = "hmac-sha256:" + ("a" * 64)
_HMAC_B = "hmac-sha256:" + ("b" * 64)
_HMAC_C = "hmac-sha256:" + ("c" * 64)


def _case(
    *,
    case_id: str,
    subject_key: str,
    reference_label: str,
    reference_source: str = "explicit_user_confirmation",
    commute_exposure: str | None = "less_outdoor",
    events: list[dict[str, object]] | None = None,
) -> EvaluationCase:
    return EvaluationCase.model_validate(
        {
            "schema_version": 1,
            "case_id": case_id,
            "subject_key": subject_key,
            "commute_exposure": commute_exposure,
            "season_bucket": "summer",
            "events": events or [],
            "reference_label": reference_label,
            "reference_source": reference_source,
        }
    )


def _feedback_event(
    recommendation_key: str,
    *,
    temperature_c: float | None,
    offset: int,
    reason: str = "too_cold",
) -> dict[str, object]:
    event: dict[str, object] = {
        "recommendation_key": recommendation_key,
        "event_type": "disliked",
        "source": "outfit_feedback",
        "reason_tags": [reason],
        "occurred_at_offset_seconds": offset,
    }
    if temperature_c is not None:
        event["temperature_c"] = temperature_c
        event["temperature_source"] = "recommendation_snapshot"
    return event


def test_evaluator_uses_production_inference_and_gold_labels() -> None:
    cold_case = _case(
        case_id="case-0001",
        subject_key=_HMAC_A,
        reference_label="indoor_cold",
        events=[
            _feedback_event(_HMAC_B, temperature_c=25.0, offset=-172_800),
            _feedback_event(_HMAC_C, temperature_c=24.0, offset=-86_400),
        ],
    )
    no_bias_case = _case(
        case_id="case-0002",
        subject_key="hmac-sha256:" + ("d" * 64),
        reference_label="no_stable_indoor_bias",
        events=[
            _feedback_event("hmac-sha256:" + ("e" * 64), temperature_c=18.0, offset=-172_800),
            _feedback_event("hmac-sha256:" + ("f" * 64), temperature_c=18.0, offset=-86_400),
        ],
    )

    report = evaluate_cases([cold_case, no_bias_case])

    assert report["gold_labelled_cases"] == 2
    assert report["metrics"]["n"] == 2
    assert report["metrics"]["accuracy"] == 1.0
    assert report["metrics"]["per_class"]["indoor_cold"]["precision"] == 1.0
    assert report["metrics"]["accuracy_ci95_wilson"] is not None
    assert report["prediction_counts"] == {"indoor_cold": 1, "no_inference": 1}


def test_annotator_only_labels_are_not_used_as_ground_truth() -> None:
    case = _case(
        case_id="case-0003",
        subject_key="hmac-sha256:" + ("1" * 64),
        reference_label="indoor_warm",
        reference_source="annotator_only",
    )

    report = evaluate_cases([case])

    assert report["annotator_only_cases_excluded_from_headline_metrics"] == 1
    assert report["gold_labelled_cases"] == 0
    assert report["metrics"]["n"] == 0
    assert report["metrics"]["accuracy"] is None


def test_direct_temperature_mismatch_events_are_supported() -> None:
    events: list[dict[str, object]] = []
    for index, char in enumerate(("2", "3", "4")):
        events.append(
            {
                "recommendation_key": "hmac-sha256:" + (char * 64),
                "event_type": "temperature_mismatch_reported",
                "source": "event_api",
                "signal_strength": "medium",
                "reason": "too_warm",
                "temperature_c": 5.0,
                "temperature_source": "event_payload",
                "signal": "indoor_warm",
                "occurred_at_offset_seconds": -(index + 1) * 86_400,
            }
        )
    case = _case(
        case_id="case-0004",
        subject_key="hmac-sha256:" + ("5" * 64),
        reference_label="indoor_warm",
        commute_exposure="more_outdoor",
        events=events,
    )

    report = evaluate_cases([case])

    assert report["case_results"][0]["predicted"] == "indoor_warm"
    assert report["metrics"]["accuracy"] == 1.0


def test_missing_temperature_fails_closed_and_is_reported() -> None:
    case = _case(
        case_id="case-0005",
        subject_key="hmac-sha256:" + ("6" * 64),
        reference_label="no_stable_indoor_bias",
        events=[
            _feedback_event("hmac-sha256:" + ("7" * 64), temperature_c=None, offset=-172_800),
            _feedback_event("hmac-sha256:" + ("8" * 64), temperature_c=None, offset=-86_400),
        ],
    )

    report = evaluate_cases([case])

    assert report["case_results"][0]["predicted"] == "no_inference"
    assert report["event_quality"]["events_missing_temperature"] == 2


def test_duplicate_subjects_are_rejected() -> None:
    first = _case(
        case_id="case-0006",
        subject_key=_HMAC_A,
        reference_label="unknown",
        reference_source="missing",
    )
    second = _case(
        case_id="case-0007",
        subject_key=_HMAC_A,
        reference_label="unknown",
        reference_source="missing",
    )

    with pytest.raises(ValueError, match="one evaluation case per subject_key"):
        evaluate_cases([first, second])


def test_raw_user_ids_are_rejected_by_the_input_contract() -> None:
    with pytest.raises(ValidationError):
        _case(
            case_id="case-0008",
            subject_key="550e8400-e29b-41d4-a716-446655440000",
            reference_label="unknown",
            reference_source="missing",
        )
