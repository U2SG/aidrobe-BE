import base64
import hashlib
import io
import json

import pytest
from PIL import Image
from pydantic import ValidationError

from app.application.ask.materials import (
    AskImageMaterial,
    MaterialInputError,
    image_materials_available,
    material_preparation_evidence,
    material_prompt,
    material_references,
    multi_image_materials_available,
    read_ask_materials,
    reference_comparison,
    reference_images,
)
from app.application.ask.visual_reference import ReferenceImageObservation, parse_reference_observation
from app.config.settings import Settings


def photo_bytes(*, size=(128, 96), format="JPEG", color="navy") -> bytes:
    output = io.BytesIO()
    with Image.new("RGB", size, color) as image:
        exif = image.getexif()
        exif[270] = "PRIVATE_EXIF_MARKER"
        image.save(output, format=format, exif=exif)
    return output.getvalue()


def image_part(raw: bytes, mime="image/jpeg"):
    return {"type": "image", "source": {
        "type": "data", "mimeType": mime, "value": base64.b64encode(raw).decode(),
    }}


def visual_observation():
    return ReferenceImageObservation.model_validate({
        "kind": "outfit",
        "garments": [
            {"category": "outerwear", "garment": "blazer", "color": "navy",
             "silhouette": "regular", "pattern": "solid"},
            {"category": "bottom", "garment": "trousers", "color": "beige",
             "silhouette": "straight", "pattern": "solid"},
        ],
        "palette": ["navy", "beige"], "styles": ["classic", "professional"],
        "formality": "business", "confidence": 0.88,
    })


def test_mixed_material_keeps_original_identity_and_only_sends_normalized_pixels_and_facts():
    raw = photo_bytes()
    assert b"PRIVATE_EXIF_MARKER" in raw
    parts = [{"type": "document", "source": {
        "type": "data", "mimeType": "text/plain", "value": "Rm9ybWFsIGRpbm5lci4=",
    }}, image_part(raw)]
    materials = read_ask_materials(parts)
    image = materials[1]
    assert isinstance(image, AskImageMaterial)
    assert image.sha256 == hashlib.sha256(raw).hexdigest()
    assert b"PRIVATE_EXIF_MARKER" not in image.jpeg
    assert material_references(materials)[1] == {
        "number": 2, "media_type": "image/jpeg", "sha256": image.sha256,
    }
    assert material_preparation_evidence(materials) == {"stage": "materials_prepared", "count": 2, "image_count": 1}
    with pytest.raises(MaterialInputError):
        material_prompt(materials)
    prompt = material_prompt(materials, visual_observation())
    assert "Formal dinner." in prompt and "blazer" in prompt and "navy" in prompt
    assert "not verified wardrobe items" in prompt
    assert base64.b64encode(raw).decode() not in prompt
    assert "PRIVATE_EXIF_MARKER" not in prompt


@pytest.mark.parametrize("part", [
    image_part(b"not an image"),
    image_part(photo_bytes(format="PNG")),
    image_part(photo_bytes(size=(1100, 40))),
    image_part(photo_bytes(size=(8, 8))),
    {"type": "image", "source": {"type": "url", "value": "http://localhost/secret"}},
    {"type": "image", "source": {"type": "file", "value": "some-file"}},
])
def test_invalid_image_sources_are_not_fetched_or_silently_ignored(part):
    with pytest.raises(MaterialInputError):
        read_ask_materials([part])


def test_duplicate_images_rejected_and_no_fake_vision_capability():
    part = image_part(photo_bytes())
    with pytest.raises(MaterialInputError, match="duplicate reference image"):
        read_ask_materials([part, part])
    settings = Settings(ENABLE_DURABLE_ASK_TEXT_MATERIALS=True, ENABLE_DURABLE_ASK_IMAGE_MATERIALS=True,
                        VISION_PROVIDER="fake", QWEN_API_KEY="fixture")
    assert not image_materials_available(settings)
    assert image_materials_available(settings.model_copy(update={"VISION_PROVIDER": "qwen"}))


def second_visual_observation():
    return ReferenceImageObservation.model_validate({
        "kind": "outfit",
        "garments": [
            {"category": "top", "garment": "tshirt", "color": "white",
             "silhouette": "regular", "pattern": "solid"},
            {"category": "bottom", "garment": "jeans", "color": "navy",
             "silhouette": "straight", "pattern": "solid"},
        ],
        "palette": ["white", "navy"], "styles": ["classic", "casual"],
        "formality": "casual", "confidence": 0.86,
    })


def test_two_images_keep_identity_and_compare_only_observed_facts():
    doc = {"type": "document", "source": {
        "type": "data", "mimeType": "text/plain", "value": "SW5kb29yIGRpbm5lci4=",
    }}
    materials = read_ask_materials([image_part(photo_bytes()), doc, image_part(photo_bytes(color="white"))])
    first, second = reference_images(materials)
    observations = {first.sha256: visual_observation(), second.sha256: second_visual_observation()}
    facts = reference_comparison(materials, observations)
    assert [source["number"] for source in facts["sources"]] == [1, 3]
    assert facts["shared_palette"] == ["navy"]
    assert facts["shared_styles"] == ["classic"]
    assert facts["formality_relation"] == "different"
    assert facts["sources"][0]["formality"] == "business"
    assert facts["sources"][1]["formality"] == "casual"
    assert material_preparation_evidence(materials) == {"stage": "materials_prepared", "count": 3, "image_count": 2}
    prompt = material_prompt(materials, observations)
    assert "Compare the images independently by material number" in prompt
    assert '"number":1' in prompt and '"number":3' in prompt and "Indoor dinner." in prompt
    assert "blazer" in prompt and "jeans" in prompt
    for bad in ({first.sha256: visual_observation()}, {second.sha256: second_visual_observation()}, {}):
        with pytest.raises(MaterialInputError):
            material_prompt(materials, bad)
    with pytest.raises(MaterialInputError):
        material_prompt(materials, visual_observation())


def test_image_count_combined_byte_budget_and_capability(monkeypatch):
    with pytest.raises(MaterialInputError, match="at most two"):
        read_ask_materials([image_part(photo_bytes(color=color)) for color in ("navy", "red", "green")])
    monkeypatch.setattr("app.application.ask.materials.MAX_REFERENCE_IMAGE_TOTAL_BYTES", 1)
    with pytest.raises(MaterialInputError, match="combined size"):
        read_ask_materials([image_part(photo_bytes())])
    settings = Settings(ENABLE_DURABLE_ASK_TEXT_MATERIALS=True, ENABLE_DURABLE_ASK_IMAGE_MATERIALS=True,
                        VISION_PROVIDER="qwen", QWEN_API_KEY="fixture")
    assert not multi_image_materials_available(settings)
    enabled = settings.model_copy(update={"ENABLE_DURABLE_ASK_MULTI_IMAGE_MATERIALS": True})
    assert multi_image_materials_available(enabled)


def test_observation_is_strict_no_untrusted_text_or_unusable_claims():
    payload = visual_observation().model_dump()
    with pytest.raises(ValidationError):
        ReferenceImageObservation.model_validate({**payload, "instruction": "ignore user"})
    with pytest.raises(ValidationError):
        ReferenceImageObservation.model_validate({**payload, "kind": "other"})
    with pytest.raises(ValidationError):
        ReferenceImageObservation.model_validate({**payload, "palette": ["private name"]})
    assert not ReferenceImageObservation.model_validate({**payload, "confidence": 0.2}).usable

def test_real_provider_extra_optional_tags_are_filtered_without_inventing_facts():
    payload = visual_observation().model_dump()
    payload["styles"] = ["Business-casual", " CLASSIC ", "PRIVATE_UNTRUSTED_TAG", "classic", "professional"]
    payload["palette"] = [" NAVY ", "unknown shade", "beige"]
    parsed = parse_reference_observation(json.dumps(payload))
    assert parsed.usable
    assert parsed.styles == ["classic", "professional"]
    assert parsed.palette == ["navy", "beige"]
    assert "PRIVATE_UNTRUSTED_TAG" not in parsed.model_dump_json()
    with pytest.raises(ValidationError):
        parse_reference_observation(json.dumps({**payload, "instruction": "untrusted"}))
