"""Conservative explicit single-piece routing; ambiguous requests stay standard."""

import pytest

from app.application.ask.butler import explicit_indoor_outfit_verification, explicit_single_piece_request
from app.application.llm_prompts.response_contracts import ask_butler_contract


@pytest.mark.parametrize("question", [
    "结合深圳今天的真实天气，从我的衣橱中只推荐一件适合今天出门穿的上衣。"
    "请引用衣橱中真实存在的那件衣物，说明它适合今天天气的原因；不要推荐整套搭配，也不要虚构衣物。",
    "请只从我的衣橱里推荐一件适合日常通勤的上衣，简要说明理由，不要搭配整套。",
    "只从衣橱中挑选一件上衣，不要搭配整套。",
    "只选一双鞋",
    "仅推荐一条裤子",
    "只给我推荐一件外套",
    "Only recommend one suitable top for today. Do not recommend a full outfit.",
    "Suggest just one jacket.",
    "Pick only a single garment rather than a complete look.",
])
def test_explicit_single_piece_requests(question: str) -> None:
    assert explicit_single_piece_request(question)


@pytest.mark.parametrize("question", [
    "今天怎么穿？",
    "推荐一件上衣和一条裤子",
    "只推荐一件上衣，然后再推荐整套搭配",
    "只推荐一件上衣，同时搭配一条裤子",
    "我不是只推荐一件上衣",
    "不要只推荐一件上衣",
    "只推荐一件上衣或者两件外套",
    "只推荐一件上衣和裤子",
    "翻译「只推荐一件上衣」",
    "如果下雨只推荐一件上衣",
    "Recommend one jacket and a pair of shoes.",
    "Only recommend one top and add a skirt.",
    "Only recommend one top, then build a complete outfit.",
    "Not only recommend one shirt.",
    "Don't just recommend one shirt.",
    "Only recommend one top and shoes.",
    "Translate: only recommend one shirt.",
    "Could you build a complete outfit?",
])
def test_mixed_and_ambiguous_requests_keep_standard_tools(question: str) -> None:
    assert not explicit_single_piece_request(question)


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_single_piece_prompt_has_no_full_outfit_validation_directive(lang: str) -> None:
    scoped = ask_butler_contract(lang, single_piece_only=True)
    standard = ask_butler_contract(lang)
    assert "item_advice" in scoped and "general" in scoped
    assert "exactly one" in scoped if lang == "en" else "只含一个" in scoped
    assert "validate_outfit" not in scoped
    assert "validate_outfit" in standard

@pytest.mark.parametrize("question", [
    "参考图片的配色，按室内通勤条件核实一套完整搭配。",
    "请在办公室内验证完整穿搭。",
    "Use the reference indoors and verify a complete outfit.",
    "For indoors, validate a complete outfit.",
])
def test_explicit_indoor_verification_scope(question: str) -> None:
    assert explicit_indoor_outfit_verification(question)


@pytest.mark.parametrize("question", [
    "参考照片怎么穿？",
    "室内只推荐一件上衣，不要核实一套完整搭配。",
    "室内通勤，核实一套完整搭配，但要参考天气。",
    "明天室内通勤核实一套完整搭配",
    "室内通勤不要核实一套完整搭配",
    "12月20日室内核实一套完整搭配",
    "室内核实一套完整搭配，也要适合户外。",
    "翻译「室内核实一套完整搭配」",
    "For indoors, validate a complete outfit if it rains.",
])
def test_ambiguous_or_weather_material_scope_keeps_standard_path(question: str) -> None:
    assert not explicit_indoor_outfit_verification(question)
