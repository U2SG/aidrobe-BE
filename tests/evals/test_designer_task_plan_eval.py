from evals.designer.runner import evaluate_corpus, load_corpus


def test_designer_task_plan_scenario_corpus_passes_every_regression_gate() -> None:
    report = evaluate_corpus(load_corpus())

    assert report["summary"]["scenario_count"] >= 20
    assert report["summary"]["failed"] == 0
    assert report["summary"]["paid_api_calls"] == 0
    assert report["summary"]["provider_calls"] == 0
    assert report["summary"]["coverage_counts"]["local-replacement"] >= 3
    assert report["summary"]["coverage_counts"]["rejection"] >= 3
    assert report["summary"]["coverage_counts"]["core-slot-transition"] >= 4
