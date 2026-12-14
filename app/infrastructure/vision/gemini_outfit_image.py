"""Gemini multi-reference outfit boards; reviewed by the existing Qwen gate."""

from __future__ import annotations

import base64
import binascii
import io
from typing import Any

import httpx
from PIL import Image

from app.config.settings import Settings
from app.infrastructure.vision.openai_image_cutout import outfit_render_prompt

_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_MAX_IMAGE_BYTES = 16 * 1024 * 1024
_MAX_PIXELS = 16_777_216


class OutfitImageUnavailable(ValueError):
    """A known configuration or non-image result that retry cannot repair."""


class GeminiOutfitImage:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def render_outfit(
        self, images: list[bytes], garments: list[str], *, emphasize_shoe_details: bool = False,
    ) -> bytes:
        if not images or len(images) != len(garments) or len(images) > 14:
            raise OutfitImageUnavailable("Invalid Gemini outfit reference count")
        key = self.settings.GEMINI_API_KEY
        if key is None or not key.get_secret_value().strip():
            raise OutfitImageUnavailable("Gemini image generation credential is unavailable")
        prompt = outfit_render_prompt(garments, emphasize_shoe_details=emphasize_shoe_details)
        parts: list[dict[str, Any]] = [{"text": prompt}]
        for image in images:
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(image).decode("ascii")}})
        if sum(len(image) for image in images) > 12 * 1024 * 1024:
            raise OutfitImageUnavailable("Gemini outfit references exceed the byte limit")
        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": {
                    "aspectRatio": "3:4",
                    "imageSize": self.settings.GEMINI_OUTFIT_IMAGE_SIZE,
                },
            },
        }
        # Existing JPEG references are bounded by the worker; no external
        # URLs, private IDs or other user data are sent to this renderer.
        url = f"{_API_BASE}/{self.settings.GEMINI_OUTFIT_IMAGE_MODEL}:generateContent"
        async with httpx.AsyncClient(timeout=self.settings.IMAGE_CUTOUT_TIMEOUT_SECONDS) as client:
            response = await client.post(
                url, headers={"x-goog-api-key": key.get_secret_value()}, json=payload,
            )
            response.raise_for_status()
            result = response.json()
        return self._decode_image(result)

    @staticmethod
    def _decode_image(result: dict[str, Any]) -> bytes:
        # Do not return text, a safety-block response, or a thought image
        # as an approved render. The existing reviewer checks the real output.
        for candidate in result.get("candidates", []):
            if candidate.get("finishReason", "STOP") != "STOP":
                continue
            for part in candidate.get("content", {}).get("parts", []):
                if part.get("thought"):
                    continue
                data = part.get("inlineData") or part.get("inline_data")
                if not isinstance(data, dict):
                    continue
                mime = data.get("mimeType") or data.get("mime_type")
                encoded = data.get("data")
                if mime not in {"image/png", "image/jpeg", "image/webp"} or not isinstance(encoded, str):
                    continue
                if len(encoded) > (_MAX_IMAGE_BYTES * 4 // 3 + 4):
                    raise OutfitImageUnavailable("Gemini generated image exceeds the byte limit")
                try:
                    decoded = base64.b64decode(encoded, validate=True)
                    if len(decoded) > _MAX_IMAGE_BYTES:
                        raise OutfitImageUnavailable("Gemini generated image exceeds the byte limit")
                    with Image.open(io.BytesIO(decoded)) as image:
                        if image.width * image.height > _MAX_PIXELS:
                            raise OutfitImageUnavailable("Gemini generated image exceeds the pixel limit")
                        output = io.BytesIO()
                        image.convert("RGB").save(output, format="PNG")
                        png = output.getvalue()
                        if len(png) > _MAX_IMAGE_BYTES:
                            raise OutfitImageUnavailable("Normalized Gemini image exceeds the byte limit")
                        return png
                except (OSError, binascii.Error) as exc:
                    raise OutfitImageUnavailable("Gemini returned invalid image data") from exc
        raise OutfitImageUnavailable("Gemini did not return a completed image")
