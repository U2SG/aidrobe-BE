"""Explicit conversation-only material commands and scoped prompt injection."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from app.application.ask.materials import AskMaterial, MaterialInputError

MATERIAL_SCOPE_CAPABILITY = "aidrobe.ask_material_scope/1"
MATERIAL_LIFECYCLE_CAPABILITY = "aidrobe.ask_material_lifecycle/1"
SCOPE_KEY = "aidrobe_material_scope"


@dataclass(frozen=True)
class MaterialScope:
    mode: Literal["retain", "reuse", "clear"]
    expected_source: str | None

    def payload(self) -> dict[str, Any]:
        return {"version": 1, "mode": self.mode, "expected_source": self.expected_source}


def read_material_scope(run_input: dict[str, Any], materials: tuple[AskMaterial, ...]) -> MaterialScope | None:
    props = run_input.get("forwardedProps")
    if not isinstance(props, dict) or SCOPE_KEY not in props:
        return None
    raw = props[SCOPE_KEY]
    if not isinstance(raw, dict) or set(raw) != {"version", "mode", "expected_source"}:
        raise MaterialInputError("invalid material scope command")
    if type(raw["version"]) is not int or raw["version"] != 1:
        raise MaterialInputError("invalid material scope version")
    mode, expected = raw["mode"], raw["expected_source"]
    if mode not in ("retain", "reuse", "clear"):
        raise MaterialInputError("invalid material scope mode")
    if expected is not None and (
        not isinstance(expected, str) or not expected or len(expected.encode()) > 512 or "\x00" in expected
    ):
        raise MaterialInputError("invalid material source")
    if mode == "retain" and not materials:
        raise MaterialInputError("retaining requires new materials")
    if mode in ("reuse", "clear") and (materials or expected is None):
        raise MaterialInputError("reusing or clearing requires the current source, not new bytes")
    return MaterialScope(mode, expected)


@dataclass(frozen=True)
class MaterialScopeInput:
    command: MaterialScope | None = None
    input_run_id: str | None = None
    input_created_at: datetime | None = None


_input: ContextVar[MaterialScopeInput | None] = ContextVar("ask_material_scope_input", default=None)
_prompt: ContextVar[str] = ContextVar("ask_material_after_setup", default="")


@contextmanager
def material_scope_input(value: MaterialScopeInput) -> Iterator[None]:
    token = _input.set(value)
    try:
        yield
    finally:
        _input.reset(token)


def current_material_scope_input() -> MaterialScopeInput:
    return _input.get() or MaterialScopeInput()


@contextmanager
def deferred_material_prompt(prompt: str) -> Iterator[None]:
    token = _prompt.set(prompt)
    try:
        yield
    finally:
        _prompt.reset(token)


def current_deferred_material_prompt() -> str:
    return _prompt.get()
