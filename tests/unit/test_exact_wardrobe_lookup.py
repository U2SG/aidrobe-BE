import pytest

from app.application.ask.exact_lookup import ExactWardrobeLookup, parse_exact_wardrobe_lookup


@pytest.mark.parametrize("question", [
    "我衣橱里有蓝色羊毛上衣吗？只告诉我有没有，不用改刚才的搭配。",
    "我的衣橱里有一件蓝色羊毛上衣吗？",
    "Do I own a blue wool top?",
    "Do I have a blue wool top in my wardrobe?",
])
def test_exact_lookup(question):
    assert parse_exact_wardrobe_lookup(question) == ExactWardrobeLookup("blue", "wool", "top")


@pytest.mark.parametrize("question", [
    "我衣橱里有蓝色羊毛上衣吗？帮我搭一套。",
    "我衣橱里有蓝色羊毛上衣吗？顺便查天气。",
    "有没有蓝色的衣服？",
    "我衣橱里有蓝色羊毛上衣或外套吗？",
    "我衣橱里有蓝色羊毛上衣吗？我还喜欢红色，记住。",
    "我衣橱里有蓝色羊毛裤子吗？",
    "Do I have a blue wool top? Recommend a look.",
    "翻译：我衣橱里有蓝色羊毛上衣吗？",
])
def test_mixed_or_ambiguous_lookup_preserves_agent_path(question):
    assert parse_exact_wardrobe_lookup(question) is None
