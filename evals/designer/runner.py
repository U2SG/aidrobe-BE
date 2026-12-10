"""Run the deterministic, provider-free Designer task-plan evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from app.application.ask.task_plan import build_designer_task_plan
from app.application.ports.llm_context import AskExecutionPolicy
from evals.designer.models import DesignerCorpus, DesignerScenario, designer_corpus_json_schema

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CORPUS = PACKAGE_DIR / "scenarios.v1.json"
DEFAULT_SCHEMA = PACKAGE_DIR / "schema.v1.json"
DEFAULT_OUTPUT = PACKAGE_DIR.parent / "reports"
JSON_REPORT = "designer-task-plan-eval.json"
MARKDOWN_REPORT = "designer-task-plan-eval.md"
_EXECUTION_ID = "00000000-0000-4000-8000-000000000001"
_POLICY = AskExecutionPolicy(
    provider="qwen",
    model="qwen-eval-fixture",
    route_mode="static",
    route_reason="designer_eval_fixture",
    complexity_score=0,
    max_rounds=4,
    max_total_tokens=20_000,
    max_output_tokens_per_round=2_000,
    timeout_seconds=90,
)


class EvaluationError(RuntimeError):
    """The committed corpus, schema, or report is malformed."""


def load_corpus(corpus_path: Path = DEFAULT_CORPUS, schema_path: Path = DEFAULT_SCHEMA) -> DesignerCorpus:
    try:
        committed_schema = json.loads(schema_path.read_text(encoding="utf-8"))
        if committed_schema != designer_corpus_json_schema():
            raise EvaluationError(f"{schema_path} has drifted from the strict Pydantic corpus contract")
        return DesignerCorpus.model_validate_json(corpus_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        raise EvaluationError(f"invalid Designer evaluation corpus or schema: {exc}") from exc


def _evaluate_scenario(scenario: DesignerScenario) -> dict[str, Any]:
    categories = {UUID(item.id): item.category for item in scenario.wardrobe}
    try:
        plan = build_designer_task_plan(
            question=scenario.question,
            item_categories=categories,
            current_outfit_ids=[UUID(item_id) for item_id in scenario.current_outfit_ids],
            selected_change_ids=[UUID(item_id) for item_id in scenario.selected_change_item_ids],
            locked_item_ids=[UUID(item_id) for item_id in scenario.locked_item_ids],
            excluded_item_ids=[UUID(item_id) for item_id in scenario.excluded_item_ids],
            redesign_all=scenario.redesign_all,
            execution_id=_EXECUTION_ID,
            budget=_POLICY,
        )
    except ValueError as exc:
        actual_error = str(exc)
        passed = (
            not scenario.expected.accepted
            and scenario.expected.error_contains is not None
            and scenario.expected.error_contains.casefold() in actual_error.casefold()
        )
        return {
            "id": scenario.id,
            "description": scenario.description,
            "coverage": scenario.coverage,
            "passed": passed,
            "expected": {
                "accepted": scenario.expected.accepted,
                "error_contains": scenario.expected.error_contains,
                "mode": scenario.expected.mode,
            },
            "actual": {"accepted": False, "error": actual_error},
            "failed_checks": [] if passed else ["expected_outcome"],
        }

    if not scenario.expected.accepted:
        return {
            "id": scenario.id,
            "description": scenario.description,
            "coverage": scenario.coverage,
            "passed": False,
            "expected": {
                "accepted": False,
                "error_contains": scenario.expected.error_contains,
                "mode": None,
            },
            "actual": {"accepted": True, "mode": plan.mode},
            "failed_checks": ["expected_rejection"],
        }

    expected = scenario.expected
    source = set(plan.source_item_ids)
    changed = set(plan.change_item_ids)
    preserved = set(plan.preserved_item_ids)
    flexible = set(plan.flexible_item_ids)
    locked_source = set(plan.locked_item_ids) & source
    excluded_source = set(plan.excluded_item_ids) & source
    expected_source_categories = {
        item.id: item.category for item in scenario.wardrobe
        if item.id in set(scenario.current_outfit_ids)
    }
    expected_locked_categories = {
        item.id: item.category for item in scenario.wardrobe
        if item.id in set(scenario.locked_item_ids)
    }
    checks = {
        "execution_identity": plan.execution_id == _EXECUTION_ID,
        "request_binding": plan.request_sha256 == hashlib.sha256(
            scenario.question.encode("utf-8")
        ).hexdigest(),
        "source_item_ids": plan.source_item_ids == sorted(scenario.current_outfit_ids),
        "source_item_categories": plan.source_item_categories == expected_source_categories,
        "locked_item_ids": plan.locked_item_ids == sorted(scenario.locked_item_ids),
        "locked_item_categories": plan.locked_item_categories == expected_locked_categories,
        "excluded_item_ids": plan.excluded_item_ids == sorted(scenario.excluded_item_ids),
        "mode": plan.mode == expected.mode,
        "target_slots": plan.target_slots == expected.target_slots,
        "required_target_slots": plan.required_target_slots == expected.required_target_slots,
        "change_item_ids": plan.change_item_ids == expected.change_item_ids,
        "preserved_item_ids": plan.preserved_item_ids == expected.preserved_item_ids,
        "flexible_item_ids": plan.flexible_item_ids == expected.flexible_item_ids,
        "minimum_replacement_count": plan.minimum_replacement_count == expected.minimum_replacement_count,
        "source_partition": source == changed | preserved | flexible
        and not (changed & preserved or changed & flexible or preserved & flexible),
        "locked_items_preserved": locked_source.issubset(preserved),
        "excluded_source_items_replaced": excluded_source.issubset(changed),
        "required_slots_allowed": set(plan.required_target_slots).issubset(plan.target_slots),
        "verification_required": plan.verification_required is True,
        "provider_budget_pinned": plan.budget is not None
        and plan.budget.provider == _POLICY.provider
        and plan.budget.model == _POLICY.model
        and plan.budget.route_mode == _POLICY.route_mode
        and plan.budget.route_reason == _POLICY.route_reason
        and plan.budget.complexity_score == _POLICY.complexity_score
        and plan.budget.policy_version == _POLICY.policy_version
        and plan.budget.max_rounds == _POLICY.max_rounds
        and plan.budget.max_total_tokens == _POLICY.max_total_tokens
        and plan.budget.max_output_tokens_per_round == _POLICY.max_output_tokens_per_round
        and plan.budget.timeout_seconds == _POLICY.timeout_seconds,
    }
    return {
        "id": scenario.id,
        "description": scenario.description,
        "coverage": scenario.coverage,
        "passed": all(checks.values()),
        "expected": {
            "accepted": True,
            "mode": expected.mode,
            "target_slots": expected.target_slots,
            "required_target_slots": expected.required_target_slots,
            "change_item_ids": expected.change_item_ids,
            "preserved_item_ids": expected.preserved_item_ids,
            "flexible_item_ids": expected.flexible_item_ids,
            "minimum_replacement_count": expected.minimum_replacement_count,
        },
        "actual": {
            "accepted": True,
            "mode": plan.mode,
            "target_slots": plan.target_slots,
            "required_target_slots": plan.required_target_slots,
            "change_item_ids": plan.change_item_ids,
            "preserved_item_ids": plan.preserved_item_ids,
            "flexible_item_ids": plan.flexible_item_ids,
            "minimum_replacement_count": plan.minimum_replacement_count,
            "request_sha256": plan.request_sha256,
        },
        "checks": checks,
        "failed_checks": [name for name, passed in checks.items() if not passed],
    }


def evaluate_corpus(corpus: DesignerCorpus) -> dict[str, Any]:
    results = [_evaluate_scenario(scenario) for scenario in corpus.scenarios]
    modes = Counter(
        result["actual"].get("mode")
        for result in results if result["actual"].get("accepted") is True
    )
    coverage = Counter(tag for scenario in corpus.scenarios for tag in scenario.coverage)
    return {
        "schema_version": corpus.schema_version,
        "summary": {
            "scenario_count": len(results),
            "passed": sum(bool(result["passed"]) for result in results),
            "failed": sum(not result["passed"] for result in results),
            "expected_rejections": sum(
                not scenario.expected.accepted for scenario in corpus.scenarios
            ),
            "mode_counts": dict(sorted(modes.items())),
            "coverage_counts": dict(sorted(coverage.items())),
            "provider_calls": 0,
            "paid_api_calls": 0,
        },
        "scenarios": results,
    }


def _markdown_report(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# Designer task-plan evaluation",
        "",
        f"- Scenarios: {summary['scenario_count']}",
        f"- Passed: {summary['passed']}",
        f"- Failed: {summary['failed']}",
        f"- Expected rejections: {summary['expected_rejections']}",
        "- Provider calls: 0 (deterministic offline evaluation)",
        "",
        "## Coverage",
        "",
        "| Coverage area | Scenarios |",
        "|---|---:|",
    ]
    lines.extend(f"| {tag} | {count} |" for tag, count in summary["coverage_counts"].items())
    lines.extend([
        "",
        "## Scenarios",
        "",
        "| Scenario | Expected / actual | Result | Failed checks |",
        "|---|---|---|---|",
    ])
    for scenario in report["scenarios"]:
        expected = scenario["expected"].get("mode") or f"reject: {scenario['expected'].get('error_contains')}"
        actual = scenario["actual"].get("mode") or f"reject: {scenario['actual'].get('error', 'unexpected')}"
        result = "PASS" if scenario["passed"] else "FAIL"
        failed = ", ".join(scenario["failed_checks"]) or "—"
        lines.append(f"| {scenario['id']} | {expected} / {actual} | {result} | {failed} |")
    lines.extend(["", "The corpus uses synthetic wardrobe IDs and a fixed provider-policy snapshot."])
    return "\n".join(lines) + "\n"


def write_reports(report: dict[str, Any], output_dir: Path = DEFAULT_OUTPUT) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / JSON_REPORT
    markdown_path = output_dir / MARKDOWN_REPORT
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    markdown_path.write_text(_markdown_report(report), encoding="utf-8", newline="\n")
    return json_path, markdown_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    try:
        report = evaluate_corpus(load_corpus(args.corpus, args.schema))
        json_path, markdown_path = write_reports(report, args.out_dir)
    except EvaluationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(_markdown_report(report), end="")
    print(f"\nReports: {json_path} and {markdown_path}")
    return 0 if report["summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
