"""gpt-image-2 product-shot cutout via the OpenAI images/edits endpoint.

Generative extraction: the model redraws the item onto a white background,
removing the person/room. Validated on real wardrobe photos in a bake-off —
`quality=low` is the cost/quality sweet spot (~$0.024/img, ~35s) and preserves
fine detail (studs, necklines, lace). It does NOT support transparent
background, so the prompt asks for solid white.

Async-slow (35-200s by quality), so this only ever runs inside the `cutout`
async job, never on a request path.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx

from app.application.ports.image_cutout import CutoutResult
from app.config.settings import Settings
from app.infrastructure.vision.qwen_vision import QwenVision

_EDITS_URL = "https://api.openai.com/v1/images/edits"

# category (from VisionResult) → the noun the prompt isolates.
_NOUN: dict[str, str] = {
    "top": "top / shirt the person is wearing",
    "bottom": "bottom garment (pants / skirt / shorts)",
    "outerwear": "jacket / coat",
    "dress": "dress",
    "shoes": "pair of shoes",
    "accessory": "accessory item",
    "other": "clothing item",
}
_DEFAULT_NOUN = "clothing item"


def _prompt(category: str, title: str | None = None, color: str | None = None) -> str:
    noun = _NOUN.get(category, _DEFAULT_NOUN)
    target = f" Target garment: {title}." if title else ""
    if color:
        target += f" Target color: {color}."
    return (
        f"Isolate ONLY the {noun} from this photo and present it as a clean flat-lay "
        "e-commerce product photo on a pure solid white (#ffffff) background."
        f"{target} Treat any other garments, including overlaid layers, as surrounding objects. Remove any "
        "person, hands, phone, mirror, hangers and the room/background. Preserve the exact "
        "color, shape, material, sleeves/straps and construction in the visible areas. "
        "Copy legible lettering and markings at their actual scale and position. Keep unclear markings "
        "indistinct. Match visible shoe toes, panel seams, surface texture, laces and sole edges. "
        "Show the complete item by finishing only the hidden parts with plain, matching construction. "
        "Use a similar angle to make the visible areas directly comparable."
    )


def outfit_render_prompt(garments: list[str], *, emphasize_shoe_details: bool = False) -> str:
    pieces = "; ".join(f"image {index}: {garment}" for index, garment in enumerate(garments, 1))
    footwear = (
        "Copy the visible toe panels, curved seams, and outsole edges from the shoe photo before "
        "completing the rear. Keep the photographed toe proportions, stitch paths and surface pattern. "
        "A smooth visible panel stays smooth. Keep any identifiable pair differences. "
        if emphasize_shoe_details else ""
    )
    return (
        "Create one photorealistic editorial fashion flat lay of these exact garments. "
        "Photograph from directly above on a seamless warm ivory matte surface. Use soft natural window "
        "light from the upper left and subtle contact shadows, with neutral white balance so the garments "
        "keep their true reference colors. Arrange the pieces with realistic relative scale, natural gravity, "
        "relaxed sleeves and believable fabric folds. Give the outfit a clear visual hierarchy and generous "
        "breathing room. Avoid a rigid grid, separate product-photo boxes, cut-and-paste borders and floating "
        "garments. Use only restrained overlap that leaves every item identifiable and its visible "
        "construction details and markings unobscured. "
        f"The numbered references show these garments: {pieces}. Show every listed garment and no extras. "
        "Match the actual color, fabric, cut, seams, fasteners and markings visible in each reference. "
        "Preserve which side each detail appears on. Do not mirror the garments. "
        "Complete portions hidden by fabric, cropping or framing in a simple way consistent with "
        "the visible design. For shoes keep every photographed feature like toe shape, panel seams, "
        "perforations or lack of them, laces where visible, and sole edge. Use a plain coherent design "
        "for the unshown heel and opening. Show complete pairs. "
        "Treat the visible seam color and routing as construction details, even where the seam is thin. "
        f"{footwear}Leave background margin around the garments. "
        "Remove people, phones, hangers and original surroundings. Use no props, mannequins, text or labels."
    )


class OpenAIImageCutout:
    def __init__(self, settings: Settings) -> None:
        if not settings.OPENAI_API_KEY:
            raise ValueError("OPENAI_API_KEY is required for the openai image cutout provider")
        self.settings = settings

    async def extract(
        self, image_bytes: bytes, category: str, *, title: str | None = None, color: str | None = None
    ) -> CutoutResult:
        if not title or not color or not self.settings.QWEN_API_KEY:
            return CutoutResult("not_called", provider_cost_cents=0)
        generated = await self._edit([image_bytes], _prompt(category, title, color))
        reviewer = QwenVision(self.settings)
        if await reviewer.matches_product_photo(image_bytes, generated, category=category, title=title, color=color):
            return CutoutResult("succeeded", generated)
        return CutoutResult("quality_rejected")

    async def render_outfit(
        self, images: list[bytes], garments: list[str], *, emphasize_shoe_details: bool = False
    ) -> bytes:
        return await self._edit(images, outfit_render_prompt(garments, emphasize_shoe_details=emphasize_shoe_details))

    async def _edit(self, images: list[bytes], prompt: str) -> bytes:
        s = self.settings
        field = "image" if len(images) == 1 else "image[]"
        files = [(field, (f"source-{index}.jpg", image, "image/jpeg")) for index, image in enumerate(images)]
        data: dict[str, Any] = {
            "model": s.OPENAI_IMAGE_MODEL,
            "prompt": prompt,
            "quality": s.IMAGE_CUTOUT_QUALITY,
            "size": "auto",
            "n": "1",
        }
        async with httpx.AsyncClient(timeout=s.IMAGE_CUTOUT_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                _EDITS_URL,
                headers={"Authorization": f"Bearer {s.OPENAI_API_KEY}"},
                files=files,
                data=data,
            )
            resp.raise_for_status()
            payload = resp.json()
        b64 = payload["data"][0].get("b64_json")
        if not b64:
            raise RuntimeError("gpt-image edit returned no image data")
        return base64.b64decode(b64)
