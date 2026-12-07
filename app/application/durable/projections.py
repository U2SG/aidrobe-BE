"""Allowlisted data that can be persisted as an Aidrobe client projection."""
import json
from functools import lru_cache
from typing import Any

from jsonschema import Draft202012Validator

from app.application.durable.control import CONTRACTS


@lru_cache
def _validator() -> Draft202012Validator:
    folder = CONTRACTS / "projections"
    schema = json.loads((folder / "aidrobe.schema.json").read_text(encoding="utf-8"))
    commit = json.loads((folder / "domain_commit_status.schema.json").read_text(encoding="utf-8"))
    # Resolve only our pinned local projection. No client-supplied ref is fetched.
    schema["properties"]["com.example.durable"]["properties"]["domain_commit"] = commit
    return Draft202012Validator(schema)


def validate_projection(value: object, *, partial: bool = False) -> dict[str, Any]:
    if not isinstance(value, dict) or any(
        not partial or error.validator != "required" for error in _validator().iter_errors(value)
    ):
        raise ValueError("unsafe Aidrobe projection")
    return value


def may_transition(current: str | None, target: str) -> bool:
    return target in {
        None: {"pending_sync"},
        "pending_sync": {"confirmed", "reconciling", "failed"},
        "reconciling": {"confirmed", "failed"},
    }.get(current, set())
