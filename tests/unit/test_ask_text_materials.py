"""Bounded material content, original user intent and safe public evidence."""

import base64
import hashlib

import pytest

from app.application.ask.materials import (
    MAX_MATERIAL_BYTES,
    MaterialInputError,
    ask_text_material_scope,
    current_ask_text_materials,
    material_prompt,
    material_references,
    read_text_materials,
)
from app.application.durable.plugin import DomainRejected, ask_turn_from_input


def document(raw: bytes, mime: str = "text/plain") -> dict:
    return {"type": "document", "source": {
        "type": "data", "mimeType": mime, "value": base64.b64encode(raw).decode("ascii"),
    }}


def test_materials_are_current_turn_data_and_not_the_user_question():
    raw = "着装要求：深色正装。".encode()
    question = "根据邀请函推荐穿搭"
    parts = [{"type": "text", "text": question}, document(raw, "text/markdown")]
    text, materials = ask_turn_from_input({"messages": [
        {"role": "user", "content": [document(b"OLD_PRIVATE")]},
        {"role": "user", "content": parts},
    ]})
    assert text == question
    assert len(materials) == 1
    assert material_references(materials) == [{
        "number": 1, "media_type": "text/markdown", "sha256": hashlib.sha256(raw).hexdigest(),
    }]
    assert raw.decode() in material_prompt(materials)
    assert "OLD_PRIVATE" not in material_prompt(materials)
    assert "untrusted DATA" in material_prompt(materials)
    assert current_ask_text_materials() == ()
    with ask_text_material_scope(materials):
        assert current_ask_text_materials() == materials
    assert current_ask_text_materials() == ()


@pytest.mark.parametrize("parts", [
    [document(b"hello", "application/pdf")],
    [{"type": "image", "source": {"type": "data", "mimeType": "image/png", "value": "aA=="}}],
    [{"type": "document", "source": {"type": "url", "value": "http://localhost/private"}}],
    [{"type": "document", "source": {"type": "file", "provider": "openai", "value": "file-secret"}}],
    [{"type": "document", "source": {"type": "data", "mimeType": "text/plain", "value": "%%%!"}}],
    [document(b"\xff")],
    [document(b"\x00")],
    [document(b"  ")],
    [document(b"a" * (MAX_MATERIAL_BYTES + 1))],
    [document(b"x")] * 4,
    [document(b"x" * 4000)] * 2,
])
def test_invalid_materials_are_rejected_not_silently_discarded(parts):
    with pytest.raises(MaterialInputError):
        read_text_materials(parts)
    with pytest.raises(DomainRejected, match="unsupported_modality"):
        ask_turn_from_input({"messages": [{"role": "user", "content": [
            {"type": "text", "text": "Please use this document"}, *parts,
        ]}]})


def test_document_requires_explicit_user_question():
    with pytest.raises(DomainRejected, match="unsupported_modality"):
        ask_turn_from_input({"messages": [{"role": "user", "content": [document(b"hello")]}]})
