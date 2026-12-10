import json

import pytest

from evals.designer.live import emit_live_eval_record, token_breakdown
from evals.designer.provider_report import (
    EvaluationError,
    LiveEvalRecord,
    ProviderPrice,
    build_provider_report,
    load_records,
)


def test_provider_report_aggregates_quality_latency_tokens_and_estimated_cost() -> None:
    records = [
        LiveEvalRecord(
            scenario="designer", provider="qwen", model="qwen-test", duration_ms=100,
            provider_requests=2, total_tokens=150, input_tokens=100, output_tokens=50,
            verified=True, unwanted_slot_changes=0, missing_expected_items=0,
        ),
        LiveEvalRecord(
            scenario="designer", provider="qwen", model="qwen-test", duration_ms=200,
            provider_requests=3, total_tokens=100, input_tokens=80, output_tokens=20,
            verified=False, unwanted_slot_changes=1, missing_expected_items=1,
        ),
        LiveEvalRecord(
            scenario="recovery", provider="qwen", model="qwen-test", duration_ms=300,
            provider_requests=1, total_tokens=150, input_tokens=100, output_tokens=50,
            recovery_correct=True,
        ),
    ]

    report = build_provider_report(records, {
        "qwen": ProviderPrice(model="qwen-test", input_usd_per_million=0.5, output_usd_per_million=1.0),
    })
    qwen = report["providers"]["qwen"]

    assert qwen["verified_completion"] == {"passed": 1, "measured": 2, "rate": 0.5}
    assert qwen["recovery_correctness"] == {"passed": 1, "measured": 1, "rate": 1.0}
    assert qwen["unwanted_slot_changes"] == {"total": 1, "measured_records": 2}
    assert qwen["missing_expected_items"] == {"total": 1, "measured_records": 2}
    assert qwen["latency_ms_by_scenario"] == {
        "designer": {"records": 2, "median": 150, "p95": 200, "max": 200},
        "recovery": {"records": 1, "median": 300, "p95": 300, "max": 300},
    }
    assert qwen["provider_requests"] == 6
    assert qwen["tokens"] == {"total": 400, "input": 280, "output": 120}
    assert qwen["estimated_cost_usd"] == pytest.approx(0.00026)
    assert qwen["cost_status"] == "estimated"


def test_provider_report_does_not_invent_cost_without_price_or_token_breakdown() -> None:
    record = LiveEvalRecord(
        scenario="recovery", provider="openai", model="gpt-test", duration_ms=20,
        provider_requests=1, total_tokens=30, recovery_correct=True,
    )
    no_price = build_provider_report([record], {})["providers"]["openai"]
    priced = build_provider_report([record], {
        "openai": ProviderPrice(model="gpt-test", input_usd_per_million=1.0, output_usd_per_million=2.0),
    })["providers"]["openai"]

    assert no_price["estimated_cost_usd"] is None
    assert no_price["cost_status"] == "pricing_not_configured"
    assert priced["estimated_cost_usd"] is None
    assert priced["cost_status"] == "incomplete_token_breakdown"


def test_live_jsonl_loader_rejects_malformed_records(tmp_path) -> None:
    path = tmp_path / "records.jsonl"
    path.write_text(json.dumps({
        "scenario": "designer", "provider": "other", "model": "x",
        "duration_ms": 10, "provider_requests": 1, "total_tokens": 1,
    }) + "\n", encoding="utf-8")

    with pytest.raises(EvaluationError, match="invalid live eval record"):
        load_records(path)


def test_live_record_helper_appends_only_when_an_artifact_path_is_configured(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "reports" / "live.jsonl"
    monkeypatch.setenv("AIDROBE_DESIGNER_LIVE_EVAL_JSONL", str(path))
    record = {
        "scenario": "designer", "provider": "qwen", "model": "qwen-test",
        "duration_ms": 10, "provider_requests": 1, "total_tokens": 2,
    }

    emit_live_eval_record(record)

    assert json.loads(path.read_text(encoding="utf-8")) == record
    assert json.loads(capsys.readouterr().out) == record


def test_unmeasured_slot_and_missing_item_metrics_remain_null() -> None:
    record = LiveEvalRecord(
        scenario="recovery", provider="openai", model="gpt-test", duration_ms=20,
        provider_requests=1, total_tokens=30, recovery_correct=True,
    )

    row = build_provider_report([record], {})["providers"]["openai"]

    assert row["unwanted_slot_changes"] == {"total": None, "measured_records": 0}
    assert row["missing_expected_items"] == {"total": None, "measured_records": 0}


def test_provider_cost_is_not_aggregated_across_different_models() -> None:
    records = [
        LiveEvalRecord(
            scenario="one", provider="qwen", model="model-a", duration_ms=10,
            provider_requests=1, total_tokens=3, input_tokens=2, output_tokens=1,
        ),
        LiveEvalRecord(
            scenario="two", provider="qwen", model="model-b", duration_ms=10,
            provider_requests=1, total_tokens=3, input_tokens=2, output_tokens=1,
        ),
    ]

    with pytest.raises(EvaluationError, match="recorded model set"):
        build_provider_report(records, {
            "qwen": ProviderPrice(model="model-a", input_usd_per_million=1, output_usd_per_million=2),
        })


def test_token_breakdown_is_null_when_a_provider_round_omits_usage() -> None:
    assert token_breakdown([
        {"total_tokens": 100, "prompt_tokens": 70, "completion_tokens": 30},
        {"total_tokens": 20, "prompt_tokens": 0, "completion_tokens": 0},
    ]) == (None, None)


def test_token_breakdown_sums_only_complete_rounds() -> None:
    assert token_breakdown([
        {"total_tokens": 100, "prompt_tokens": 70, "completion_tokens": 30},
        {"total_tokens": 20, "prompt_tokens": 15, "completion_tokens": 5},
    ]) == (85, 35)


def test_token_breakdown_does_not_treat_all_zero_usage_as_a_free_request() -> None:
    assert token_breakdown([
        {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0},
    ]) == (None, None)


def test_provider_report_exposes_the_denominator_for_partially_measured_slot_metrics() -> None:
    records = [
        LiveEvalRecord(
            scenario="designer", provider="qwen", model="qwen-test", duration_ms=10,
            provider_requests=1, total_tokens=3, verified=True, unwanted_slot_changes=1,
        ),
        LiveEvalRecord(
            scenario="recovery", provider="qwen", model="qwen-test", duration_ms=10,
            provider_requests=1, total_tokens=3, recovery_correct=True,
        ),
    ]

    row = build_provider_report(records, {})["providers"]["qwen"]

    assert row["unwanted_slot_changes"] == {"total": 1, "measured_records": 1}
    assert row["missing_expected_items"] == {"total": None, "measured_records": 0}


def test_provider_price_requires_the_exact_model_that_was_evaluated() -> None:
    record = LiveEvalRecord(
        scenario="designer", provider="qwen", model="qwen-test", duration_ms=10,
        provider_requests=1, total_tokens=3, input_tokens=2, output_tokens=1,
    )

    with pytest.raises(EvaluationError, match="does not exactly match"):
        build_provider_report([record], {
            "qwen": ProviderPrice(model="another-model", input_usd_per_million=1, output_usd_per_million=2),
        })


def test_live_record_rejects_inconsistent_token_totals() -> None:
    with pytest.raises(ValueError, match="must equal total_tokens"):
        LiveEvalRecord(
            scenario="designer", provider="qwen", model="qwen-test", duration_ms=10,
            provider_requests=1, total_tokens=100, input_tokens=70, output_tokens=20,
        )
