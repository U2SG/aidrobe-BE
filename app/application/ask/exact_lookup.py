"""A narrow factual lookup, not an intent classifier or outfit recommender.

Only complete questions naming one recorded primary color, material and
category qualify. All other language remains on the existing Agent path.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

_COLORS = {
    "蓝色": "blue", "藏蓝色": "navy", "白色": "white", "黑色": "black", "灰色": "gray",
    "红色": "red", "绿色": "green", "米色": "beige", "棕色": "brown", "粉色": "pink",
    "紫色": "purple", "黄色": "yellow",
}
_MATERIALS = {
    "羊毛": "wool", "羊绒": "cashmere", "棉质": "cotton", "亚麻": "linen", "丝质": "silk",
    "皮质": "leather", "牛仔": "denim",
}
_CATEGORIES = {"上衣": "top", "下装": "bottom", "外套": "outerwear", "连衣裙": "dress", "鞋子": "shoes"}


def _alternatives(values: Iterable[str]) -> str:
    return "|".join(re.escape(value) for value in sorted(values, key=len, reverse=True))


_ZH_QUERY = re.compile(
    rf"(?:我(?:的)?)?衣橱(?:里|中)?(?:有没有|有)(?:一件|一条|一双)?"
    rf"(?P<color>{_alternatives(_COLORS)})(?P<material>{_alternatives(_MATERIALS)})"
    rf"(?:的)?(?P<category>{_alternatives(_CATEGORIES)})(?:吗|么)[？?。]?"
    r"(?:只告诉我有没有[，,]?(?:不用|不要|别)改(?:刚才的|这套|当前的)搭配[。！!]?)?"
)
_EN_QUERY = re.compile(
    rf"do i (?:have|own) (?:a |an )?(?P<color>{_alternatives(set(_COLORS.values()))}) "
    rf"(?P<material>{_alternatives(set(_MATERIALS.values()))}) "
    rf"(?P<category>{_alternatives(set(_CATEGORIES.values()))})"
    r"(?: in my (?:wardrobe|closet))?\?",
    re.I,
)


@dataclass(frozen=True)
class ExactWardrobeLookup:
    color: str
    material: str
    category: str

    def label(self, *, english: bool) -> str:
        if english:
            return f"{self.color} {self.material} {self.category}"
        color = next(k for k, v in _COLORS.items() if v == self.color)
        material = next(k for k, v in _MATERIALS.items() if v == self.material)
        category = next(k for k, v in _CATEGORIES.items() if v == self.category)
        return f"{color}{material}{category}"


def parse_exact_wardrobe_lookup(question: str) -> ExactWardrobeLookup | None:
    value = question.strip()
    if match := _ZH_QUERY.fullmatch(value):
        return ExactWardrobeLookup(
            _COLORS[match["color"]], _MATERIALS[match["material"]], _CATEGORIES[match["category"]],
        )
    if match := _EN_QUERY.fullmatch(value):
        return ExactWardrobeLookup(match["color"].lower(), match["material"].lower(), match["category"].lower())
    return None
