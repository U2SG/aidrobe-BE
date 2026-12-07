"""Server-owned product catalogues. A model can select only a granted entry."""

import json
from collections.abc import Iterable
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

_CONTRACT = Path(__file__).resolve().parents[3] / "contracts/durable-profile/tool-manifest.schema.json"


@lru_cache
def manifest_validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(_CONTRACT.read_text(encoding="utf-8")))


class ToolPolicyError(ValueError):
    pass


class ToolCatalog:
    def __init__(self, product_code: str, manifests: Iterable[dict[str, Any]]) -> None:
        if not product_code:
            raise ValueError("missing product code")
        self.product_code = product_code
        self._entries: dict[str, dict[str, Any]] = {}
        for source in manifests:
            entry = deepcopy(source)
            manifest_validator().validate(entry)
            if entry.get("product_code") != product_code or entry["name"] in self._entries:
                raise ValueError("wrong product or duplicate tool")
            schemas = ("parameters", "result_schema") if entry["execution_target"] == "frontend" else (
                "input_schema", "output_schema",
            )
            for key in schemas:
                Draft202012Validator.check_schema(entry[key])
            self._entries[entry["name"]] = entry

    def entries(self) -> list[dict[str, Any]]:
        return deepcopy(list(self._entries.values()))

    def authorize(
        self, product: str, name: str, scopes: frozenset[str], *, target: str,
    ) -> dict[str, Any]:
        entry = self._entries.get(name)
        if (product != self.product_code or entry is None or entry["execution_target"] != target
                or not scopes.issuperset(entry["permission_scopes"])):
            raise ToolPolicyError("tool_permission_denied")
        return deepcopy(entry)


def check_payload(schema: dict[str, Any], value: object, error_code: str) -> None:
    if not Draft202012Validator(schema, format_checker=FormatChecker()).is_valid(value):
        raise ToolPolicyError(error_code)
