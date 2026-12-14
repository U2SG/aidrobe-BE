import base64
import io

import httpx
import pytest
from PIL import Image

from app.config.settings import Settings
from app.infrastructure.vision.gemini_outfit_image import GeminiOutfitImage
from app.infrastructure.vision.openai_image_cutout import outfit_render_prompt


async def test_gemini_reuses_outfit_prompt_and_sends_only_reference_images(monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (20, 30), "navy").save(buf, "JPEG")
    sample = buf.getvalue()
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        captured.update(json.loads(request.content))
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.url.path.endswith("/gemini-3.1-flash-image:generateContent")
        assert not request.url.query
        assert request.headers["x-goog-api-key"] == "fixture"
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": "ignored"},
            {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(sample).decode()}},
        ]}}]})

    original = httpx.AsyncClient

    def client(**kwargs):
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("app.infrastructure.vision.gemini_outfit_image.httpx.AsyncClient", client)
    settings = Settings(GEMINI_API_KEY="fixture")
    garments = ["top: navy shirt", "bottom: black pants"]
    result = await GeminiOutfitImage(settings).render_outfit([sample, sample], garments)
    assert captured["contents"][0]["parts"][0]["text"] == outfit_render_prompt(garments)
    assert len(captured["contents"][0]["parts"]) == 3
    assert captured["generationConfig"]["imageConfig"]["imageSize"] == "1K"
    with Image.open(io.BytesIO(result)) as image:
        assert image.format == "PNG"


@pytest.mark.parametrize("payload", [
    {"candidates": []},
    {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]},
    {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "No image"}]}}]},
])
def test_no_image_is_not_a_success(payload):
    with pytest.raises(ValueError, match="completed image"):
        GeminiOutfitImage._decode_image(payload)
