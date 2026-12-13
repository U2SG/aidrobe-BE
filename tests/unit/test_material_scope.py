"""Strict vendor extension commands; raw attachments cannot accompany reuse."""

import pytest

from app.application.ask.material_scope import read_material_scope
from app.application.ask.materials import MaterialInputError, read_ask_materials
from tests.unit.test_ask_text_materials import document


def command(mode, expected, **extra):
    return {"forwardedProps": {"aidrobe_material_scope": {
        "version": 1, "mode": mode, "expected_source": expected, **extra,
    }}}


def test_explicit_scope_commands_and_legacy_input():
    materials = read_ask_materials([document(b"reference")])
    assert read_material_scope({}, materials) is None
    retained = read_material_scope(command("retain", None), materials)
    assert retained is not None and retained.mode == "retain"
    reused = read_material_scope(command("reuse", "source"), ())
    assert reused is not None and reused.expected_source == "source"
    cleared = read_material_scope(command("clear", "source"), ())
    assert cleared is not None and cleared.mode == "clear"


@pytest.mark.parametrize(("mode", "source", "new_bytes"), [
    ("retain", None, False), ("reuse", None, False), ("clear", None, False),
    ("reuse", "source", True), ("clear", "source", True), ("unknown", None, True),
    ("retain", 4, True), ("reuse", "", False), ("reuse", "a" * 513, False),
])
def test_invalid_scope_commands_rejected(mode, source, new_bytes):
    materials = read_ask_materials([document(b"reference")]) if new_bytes else ()
    with pytest.raises(MaterialInputError):
        read_material_scope(command(mode, source), materials)


def test_unrecognized_scope_fields_and_version_are_rejected():
    for payload in (command("reuse", "source", raw="private"), command("reuse", "source", version=True)):
        with pytest.raises(MaterialInputError):
            read_material_scope(payload, ())
