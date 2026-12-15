"""Aggregate opt-in live Designer provider quality, latency, usage and cost records."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from evals.designer.runner import EvaluationError

Provider = Literal["openai", "qwen"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LiveEvalRecord(StrictModel):
    scenario: str = Field(min_length=1)
    provider: Provider
    model: str = Field(min_length=1)
    duration_ms: int = Field(ge=0)
    provider_requests: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    verified: bool | None = None
    unwanted_slot_changes: int | None = Field(default=None, ge=0)
    missing_expected_items: int | None = Field(default=None, ge=0)
    recovery_correct: bool | None = None
    budget_exhausted: bool | None = None

    @model_validator(mode="after")
    def token_totals_are_consistent(self) -> LiveEvalRecord:
        if (
            self.input_tokens is not None
            and self.output_tokens is not None
            and self.input_tokens + self.output_tokens != self.total_tokens
        ):
            raise ValueError("input_tokens + output_tokens must equal total_tokens")
        return self


class ProviderPrice(StrictModel):
    model: str = Field(min_length=1)
    input_usd_per_million: float = Field(ge=0, allow_inf_nan=False)
    output_usd_per_million: float = Field(ge=0, allow_inf_nan=False)


def load_records(path: Path) -> list[LiveEvalRecord]:
    records: list[LiveEvalRecord] = []
    try:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                records.append(LiveEvalRecord.model_validate_json(line))
            except (ValidationError, ValueError) as exc:
                raise EvaluationError(f"invalid live eval record at line {line_number}: {exc}") from exc
    except OSError as exc:
        raise EvaluationError(f"cannot read live eval JSONL {path}: {exc}") from exc
    if not records:
        raise EvaluationError("live eval JSONL contains no records")
    return records


def _percentile(values: list[int], percentile: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percentile * len(ordered)) - 1)]


def _provider_summary(
    provider: Provider,
    records: list[LiveEvalRecord],
    price: ProviderPrice | None,
) -> dict[str, Any]:
    total_tokens = sum(record.total_tokens for record in records)
    input_records = [record for record in records if record.input_tokens is not None]
    output_records = [record for record in records if record.output_tokens is not None]
    input_tokens = sum(record.input_tokens or 0 for record in records)
    output_tokens = sum(record.output_tokens or 0 for record in records)
    verified = [record.verified for record in records if record.verified is not None]
    recovery = [record.recovery_correct for record in records if record.recovery_correct is not None]
    budget = [record.budget_exhausted for record in records if record.budget_exhausted is not None]
    unwanted = [
        record.unwanted_slot_changes for record in records
        if record.unwanted_slot_changes is not None
    ]
    missing_expected = [
        record.missing_expected_items for record in records
        if record.missing_expected_items is not None
    ]
    latency_by_scenario: dict[str, list[int]] = {}
    for record in records:
        latency_by_scenario.setdefault(record.scenario, []).append(record.duration_ms)
    cost: float | None = None
    if price is not None and len(input_records) == len(records) and len(output_records) == len(records):
        cost = (
            input_tokens * price.input_usd_per_million
            + output_tokens * price.output_usd_per_million
        ) / 1_000_000
    cost_status = (
        "pricing_not_configured" if price is None
        else "estimated" if cost is not None
        else "incomplete_token_breakdown"
    )
    return {
        "provider": provider,
        "records": len(records),
        "models": sorted({record.model for record in records}),
        "verified_completion": {
            "passed": sum(value is True for value in verified),
            "measured": len(verified),
            "rate": sum(value is True for value in verified) / len(verified) if verified else None,
        },
        "unwanted_slot_changes": {
            "total": sum(unwanted) if unwanted else None,
            "measured_records": len(unwanted),
        },
        "missing_expected_items": {
            "total": sum(missing_expected) if missing_expected else None,
            "measured_records": len(missing_expected),
        },
        "recovery_correctness": {
            "passed": sum(value is True for value in recovery),
            "measured": len(recovery),
            "rate": sum(value is True for value in recovery) / len(recovery) if recovery else None,
        },
        "budget_exhaustion": {
            "exhausted": sum(value is True for value in budget),
            "measured": len(budget),
        },
        "latency_ms_by_scenario": {
            scenario: {
                "records": len(durations),
                "median": statistics.median(durations),
                "p95": _percentile(durations, 0.95),
                "max": max(durations),
            }
            for scenario, durations in sorted(latency_by_scenario.items())
        },
        "provider_requests": sum(record.provider_requests for record in records),
        "tokens": {
            "total": total_tokens,
            "input": input_tokens if len(input_records) == len(records) else None,
            "output": output_tokens if len(output_records) == len(records) else None,
        },
        "estimated_cost_usd": round(cost, 8) if cost is not None else None,
        "cost_status": cost_status,
    }


def build_provider_report(
    records: list[LiveEvalRecord],
    prices: dict[Provider, ProviderPrice],
) -> dict[str, Any]:
    grouped: dict[Provider, list[LiveEvalRecord]] = {"openai": [], "qwen": []}
    for record in records:
        grouped[record.provider].append(record)
    for provider, price in prices.items():
        actual_models = {record.model for record in grouped[provider]}
        if actual_models != {price.model}:
            raise EvaluationError(
                f"{provider} pricing model {price.model!r} does not exactly match "
                f"the recorded model set {sorted(actual_models)}"
            )
    return {
        "report_version": 1,
        "records": len(records),
        "providers": {
            provider: _provider_summary(provider, provider_records, prices.get(provider))
            for provider, provider_records in grouped.items() if provider_records
        },
        "pricing": {
            provider: price.model_dump(mode="json") for provider, price in sorted(prices.items())
        },
        "notes": [
            "Estimated costs use the explicitly supplied per-million-token prices; they are not provider invoices.",
            "Cost is null if pricing or input/output token breakdown is missing.",
            "Only measured fields contribute to quality rates; null means the scenario did not measure that dimension.",
        ],
    }


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Designer live provider comparison",
        "",
        f"- Records: {report['records']}",
        "- This report aggregates opt-in live-provider runs; normal CI does not call paid APIs.",
        "",
        "| Provider | Model(s) | Verified | Unwanted changes | Missing items | Recovery | "
        "Latency by scenario (median / p95 ms) | Requests | Tokens | Estimated cost (USD) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for provider, row in report["providers"].items():
        verified = row["verified_completion"]
        recovery = row["recovery_correctness"]
        verified_text = (
            f"{verified['passed']}/{verified['measured']}" if verified["measured"] else "n/a"
        )
        recovery_text = (
            f"{recovery['passed']}/{recovery['measured']}" if recovery["measured"] else "n/a"
        )
        cost = (
            f"{row['estimated_cost_usd']:.8f}" if row["estimated_cost_usd"] is not None
            else row["cost_status"]
        )
        unwanted_metric = row["unwanted_slot_changes"]
        missing_metric = row["missing_expected_items"]
        unwanted = (
            f"{unwanted_metric['total']} ({unwanted_metric['measured_records']} measured)"
            if unwanted_metric["total"] is not None else "n/a"
        )
        missing = (
            f"{missing_metric['total']} ({missing_metric['measured_records']} measured)"
            if missing_metric["total"] is not None else "n/a"
        )
        latency = "; ".join(
            f"{scenario}: {metrics['median']} / {metrics['p95']}"
            for scenario, metrics in row["latency_ms_by_scenario"].items()
        )
        lines.append(
            f"| {provider} | {', '.join(row['models'])} | {verified_text} | "
            f"{unwanted} | {missing} | {recovery_text} | {latency} | "
            f"{row['provider_requests']} | {row['tokens']['total']} | {cost} |"
        )
    lines.extend(["", "## Interpretation", ""])
    lines.extend(f"- {note}" for note in report["notes"])
    return "\n".join(lines) + "\n"


def write_report(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "designer-live-provider-report.json"
    markdown_path = output_dir / "designer-live-provider-report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    markdown_path.write_text(_markdown(report), encoding="utf-8", newline="\n")
    return json_path, markdown_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="JSONL emitted by opt-in live acceptance tests")
    parser.add_argument("--out-dir", type=Path, default=Path("evals/reports"))
    for provider in ("openai", "qwen"):
        parser.add_argument(f"--{provider}-model")
        parser.add_argument(f"--{provider}-input-usd-per-million", type=float)
        parser.add_argument(f"--{provider}-output-usd-per-million", type=float)
    args = parser.parse_args()
    try:
        prices: dict[Provider, ProviderPrice] = {}
        providers: tuple[Provider, ...] = ("openai", "qwen")
        for provider in providers:
            model = getattr(args, f"{provider}_model")
            input_price = getattr(args, f"{provider}_input_usd_per_million")
            output_price = getattr(args, f"{provider}_output_usd_per_million")
            if model is not None and input_price is not None and output_price is not None:
                prices[provider] = ProviderPrice(
                    model=model,
                    input_usd_per_million=input_price,
                    output_usd_per_million=output_price,
                )
            elif any(value is not None for value in (model, input_price, output_price)):
                raise EvaluationError(
                    f"{provider} pricing requires an exact model ID and both input/output prices"
                )
        report = build_provider_report(load_records(args.input), prices)
        json_path, markdown_path = write_report(report, args.out_dir)
    except (EvaluationError, ValidationError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(_markdown(report), end="")
    print(f"\nReports: {json_path} and {markdown_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
