"""Bounded material content, original user intent and safe public evidence."""

import base64
import hashlib

import pytest

from app.application.ask.materials import (
    MAX_MATERIAL_BYTES,
    MaterialInputError,
    ask_text_material_scope,
    current_ask_text_materials,
    material_preparation_evidence,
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

def test_client_extracted_pdf_keeps_page_provenance_without_original_binary():
    raw = "[PDF page 2]\nDress code: dark suit.".encode()
    part = document(raw)
    source = {"version": 1, "total_pages": 3, "text_pages": [2]}
    part["metadata"] = {"aidrobe_pdf_text": source}
    materials = read_text_materials([part])
    assert material_references(materials)[0]["pdf_text_source"] == source
    assert material_preparation_evidence(materials) == {
        "stage": "materials_prepared", "count": 1, "pdf_text_count": 1, "pdf_partial_count": 1,
    }
    prompt = material_prompt(materials)
    assert "client-reported" in prompt
    assert "not the original PDF" in prompt
    assert "Do not claim to have seen missing pages" in prompt
    assert "Dress code: dark suit." in prompt


@pytest.mark.parametrize("source", [
    None, {}, {"version": 2, "total_pages": 3, "text_pages": [1]},
    {"version": 1, "total_pages": 21, "text_pages": [1]},
    {"version": 1, "total_pages": 2, "text_pages": [True]},
    {"version": 1, "total_pages": 2, "text_pages": [1, 1]},
    {"version": 1, "total_pages": 2, "text_pages": [2, 1]},
    {"version": 1, "total_pages": 2, "text_pages": [3]},
    {"version": 1, "total_pages": 2, "text_pages": []},
    {"version": 1, "total_pages": 2, "text_pages": [1], "raw": "private"},
])
def test_reject_malformed_pdf_text_metadata(source):
    part = document(b"text")
    part["metadata"] = {"aidrobe_pdf_text": source}
    with pytest.raises(MaterialInputError):
        read_text_materials([part])


def test_pdf_metadata_requires_plain_text():
    part = document(b"text", "text/csv")
    part["metadata"] = {"aidrobe_pdf_text": {"version": 1, "total_pages": 1, "text_pages": [1]}}
    with pytest.raises(MaterialInputError):
        read_text_materials([part])
