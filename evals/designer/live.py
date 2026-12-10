"""Helpers used only by explicitly enabled live-provider acceptance tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def emit_live_eval_record(record: dict[str, Any]) -> None:
    """Print one machine-readable record and optionally append it to a JSONL artifact."""
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    print(line, flush=True)
    destination = os.getenv("AIDROBE_DESIGNER_LIVE_EVAL_JSONL")
    if destination:
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line + "\n")


def token_breakdown(rounds: list[dict[str, Any]]) -> tuple[int | None, int | None]:
    """Return complete provider input/output totals, or null when any round is incomplete."""
    if not rounds:
        return None, None
    input_total = 0
    output_total = 0
    for entry in rounds:
        total = max(0, int(entry.get("total_tokens") or 0))
        input_tokens = max(0, int(entry.get("prompt_tokens") or 0))
        output_tokens = max(0, int(entry.get("completion_tokens") or 0))
        if total <= 0 or input_tokens + output_tokens != total:
            return None, None
        input_total += input_tokens
        output_total += output_tokens
    return input_total, output_total
