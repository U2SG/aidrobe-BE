"""Outfit validation must use the weather evidence requested during the turn."""

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.application.ask.butler import AskButler, explicit_weather_requirement
from app.application.ask.design_types import StylingConstraints
from app.application.ports.llm_context import (
    DESIGNER_CONTEXT_POLICY_VERSION,
    SELF_CORRECTION_POLICY_VERSION,
    AskExecutionPolicy,
    ask_execution_policy,
)
from app.application.ports.weather import WeatherInfo
from app.infrastructure.persistence.models.user import User
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

TODAY = date(2026, 1, 7)


def reading(place: str, temperature: float) -> WeatherInfo:
    return WeatherInfo(temperature, temperature, 0.3, "Cloudy", location_name=place)


class Weather:
    def __init__(self) -> None:
        self.current: dict[str, WeatherInfo] = {}
        self.forecasts: dict[tuple[str, date], WeatherInfo] = {}
        self.current_calls: list[str] = []
        self.raise_for: set[str] = set()

    async def get_weather(self, city: str) -> WeatherInfo:
        return await self.get_today(city)

    async def get_today(self, location: str) -> WeatherInfo:
        self.current_calls.append(location)
        return self.current[location]

    async def get_forecast(self, location: str, target_date: date) -> WeatherInfo | None:
        if location in self.raise_for:
            raise RuntimeError("Weather unavailable")
        return self.forecasts.get((location, target_date))


async def build_butler(
    session: AsyncSession, weather: Weather | None, *, requested_date: date | None = TODAY,
    question: str = "", design_constraints: StylingConstraints | None = None,
) -> AskButler:
    user_id = uuid.uuid4()
    session.add(User(id=user_id))
    await session.flush()
    items = [
        WardrobeItem(
            user_id=user_id, title=category, category=category, color_main="blue",
            status="wearable", season_tags={"tags": ["all_season"]},
        )
        for category in ("top", "bottom", "shoes", "outerwear")
    ]
    session.add_all(items)
    await session.commit()
    # Tool reads intentionally use another connection, so expose the fixture rows to it.
    assert isinstance(session.bind, AsyncConnection)
    await session.bind.commit()
    return AskButler(
        session, user_id, items, today=TODAY, location="Home", weather=weather,
        lang="en", focused_item_id=None, excluded_ids=set(),
        context={"date": requested_date.isoformat()} if requested_date else None,
        question=question, design_constraints=design_constraints,
    )


@pytest.mark.parametrize("when", [None, "today", TODAY.isoformat()])
async def test_date_validation_reuses_current_weather_city_and_checks_temperature(
    db_session: AsyncSession, when: str | None,
) -> None:
    weather = Weather()
    weather.current["City A"] = reading("City A", 4)
    butler = await build_butler(db_session, weather)
    observed = await butler.get_weather({"place": "City A", "when": "now"})
    assert observed.content["place"] == observed.content["location_name"] == "City A"
    assert observed.content["kind"] == "current" and "City A" in observed.summary
    args = {"when": when} if when else {}

    cold = await butler.validate_outfit({**args, "positions": [1, 2, 3]})
    assert cold.content == {"valid": False, "missing_categories": ["outerwear"]}
    complete = await butler.validate_outfit({**args, "positions": [1, 2, 3, 4]})
    assert complete.content["valid"] is True and complete.content["weather_checked"] is True


async def test_validation_accepts_the_display_name_of_the_saved_location(db_session: AsyncSession) -> None:
    # A GPS location is stored as coordinates; get_weather shows the district name and
    # models pass that name back. It must resolve to the same reading, not be rejected.
    weather = Weather()
    weather.forecasts["Home", TODAY] = reading("Huangpu", 4)
    butler = await build_butler(db_session, weather)
    observed = await butler.get_weather({"when": "today"})
    assert (observed.content["place"], observed.content["location_name"]) == ("Home", "Huangpu")

    cold = await butler.validate_outfit({"positions": [1, 2, 3], "place": "Huangpu"})
    assert cold.content == {"valid": False, "missing_categories": ["outerwear"]}
    complete = await butler.validate_outfit({"positions": [1, 2, 3, 4], "place": "Huangpu"})
    assert complete.content["valid"] is True and complete.content["weather_checked"] is True
    approved = await butler.resolve_reply("outfit", [1, 2, 3, 4], tools_completed=True, focus_rejected=False)
    assert approved is not None


async def test_latest_current_weather_takes_precedence_over_earlier_warm_forecast(
    db_session: AsyncSession,
) -> None:
    weather = Weather()
    weather.forecasts["City A", TODAY] = reading("City A", 24)
    weather.current["City A"] = reading("City A", 4)
    butler = await build_butler(db_session, weather)
    await butler.get_weather({"place": "City A", "when": "today"})
    await butler.get_weather({"place": "City A", "when": "now"})

    result = await butler.validate_outfit({"positions": [1, 2, 3], "when": "today"})
    assert result.content == {"valid": False, "missing_categories": ["outerwear"]}


@pytest.mark.parametrize("has_forecast", [True, False])
async def test_now_requires_actual_current_weather_including_today_fallback(
    db_session: AsyncSession, has_forecast: bool,
) -> None:
    weather = Weather()
    weather.current["City A"] = reading("City A", 4)
    if has_forecast:
        weather.forecasts["City A", TODAY] = reading("City A", 24)
    butler = await build_butler(db_session, weather)
    observed = await butler.get_weather({"place": "City A", "when": "today"})
    assert observed.content["kind"] == ("daily_forecast" if has_forecast else "current")

    result = await butler.validate_outfit({"positions": [1, 2, 3, 4], "when": "now"})
    assert result.content["valid"] is not has_forecast
    if not has_forecast:
        assert result.content["weather_checked"] is True


async def test_cached_repeat_becomes_latest_city_but_explicit_city_stays_independent(
    db_session: AsyncSession,
) -> None:
    weather = Weather()
    weather.current = {"City A": reading("City A", 4), "City B": reading("City B", 24)}
    butler = await build_butler(db_session, weather)
    for city in ("City A", "City B", "City A"):
        await butler.get_weather({"place": city, "when": "now"})
    assert weather.current_calls == ["City A", "City B"]

    latest = await butler.validate_outfit({"positions": [1, 2, 3]})
    assert latest.content == {"valid": False, "missing_categories": ["outerwear"]}
    explicit = await butler.validate_outfit({"positions": [1, 2, 3], "place": "City B"})
    assert explicit.content["valid"] is True


async def test_weather_cannot_cross_explicit_city_or_date(db_session: AsyncSession) -> None:
    tomorrow = TODAY + timedelta(days=1)
    weather = Weather()
    weather.forecasts["City A", tomorrow] = reading("City A", 4)
    butler = await build_butler(db_session, weather, requested_date=None)
    await butler.get_weather({"place": "City A", "when": "tomorrow"})

    for args in ({"place": "City A", "when": "today"}, {"place": "City B", "when": "tomorrow"}):
        result = await butler.validate_outfit({**args, "positions": [1, 2, 3, 4]})
        assert result.content["valid"] is False
    correct = await butler.validate_outfit({"place": "City A", "when": "tomorrow", "positions": [1, 2, 3, 4]})
    assert correct.content["valid"] is True and correct.content["date"] == tomorrow.isoformat()


async def test_approved_outfit_stays_bound_to_its_city_until_revalidated(db_session: AsyncSession) -> None:
    weather = Weather()
    weather.current = {"City A": reading("City A", 24), "City B": reading("City B", 4)}
    butler = await build_butler(db_session, weather)
    await butler.get_weather({"place": "City A", "when": "now"})
    assert (await butler.validate_outfit({"positions": [1, 2, 3]})).content["valid"] is True
    await butler.get_weather({"place": "City B", "when": "now"})

    approved = await butler.resolve_reply("outfit", [1, 2, 3], tools_completed=True, focus_rejected=False)
    assert approved is not None
    assert [item.category for item in approved] == ["top", "bottom", "shoes"]
    assert (await butler.validate_outfit({"positions": [1, 2, 3]})).content["valid"] is False
    assert await butler.resolve_reply("outfit", [1, 2, 3], tools_completed=True, focus_rejected=False) is None


@pytest.mark.parametrize("raises", [False, True])
async def test_failed_latest_city_does_not_borrow_other_city_or_keep_old_approval(
    db_session: AsyncSession, raises: bool,
) -> None:
    tomorrow = TODAY + timedelta(days=1)
    weather = Weather()
    weather.forecasts["City A", tomorrow] = reading("City A", 24)
    if raises:
        weather.raise_for.add("City B")
    butler = await build_butler(db_session, weather, requested_date=tomorrow)
    await butler.get_weather({"place": "City A", "when": "tomorrow"})
    assert (await butler.validate_outfit({"positions": [1, 2, 3]})).content["valid"] is True
    failure = await butler.registry.execute("get_weather", {"place": "City B", "when": "tomorrow"})
    assert "error" in failure.content

    result = await butler.validate_outfit({"positions": [1, 2, 3]})
    assert result.content["valid"] is False
    assert await butler.resolve_reply("outfit", [1, 2, 3], tools_completed=True, focus_rejected=False) is None


@pytest.mark.parametrize("provider_available", [False, True])
async def test_no_available_weather_preserves_honest_degradation(
    db_session: AsyncSession, provider_available: bool,
) -> None:
    weather = Weather() if provider_available else None
    butler = await build_butler(db_session, weather, requested_date=TODAY + timedelta(days=1))
    failure = await butler.get_weather({"place": "City A", "when": "tomorrow"})
    assert "error" in failure.content
    assert failure.content["place"] == "City A"

    result = await butler.validate_outfit({"positions": [1, 2, 3]})
    assert result.content["valid"] is True and result.content["weather_checked"] is False
    if weather is not None:
        assert weather.current_calls == []


@pytest.mark.parametrize(("question", "required"), [
    ("明天我要在北京参加商务活动，帮我根据明天的实际天气搭配。", True),
    ("先查询北京明天的天气，再给我正式搭配。", True),
    ("Plan an outfit based on tomorrow's forecast.", True),
    ("明天气温4度，根据我提供的天气设计。", False),
    ("根据室外寒冷的天气做个假设搭配。", False),
    ("结合明天的天气，如果天气不可用也可以给条件式方案。", False),
    ("不需要查询天气，给我室内搭配。", False),
])
def test_weather_requirement_is_explicit_not_ordinary_context(question, required):
    assert explicit_weather_requirement(question) is required


@pytest.mark.parametrize("available", [False, True])
async def test_required_designer_weather_cannot_be_bypassed_by_season_only_validation(
    db_session: AsyncSession, available: bool,
) -> None:
    tomorrow = TODAY + timedelta(days=1)
    weather = Weather()
    if available:
        weather.forecasts["City A", tomorrow] = reading("City A", 4)
    policy = AskExecutionPolicy(
        provider="qwen", model="test", route_mode="static", route_reason="static_provider",
        complexity_score=3, max_rounds=5, max_total_tokens=16000,
        max_output_tokens_per_round=2048, timeout_seconds=30, policy_version=DESIGNER_CONTEXT_POLICY_VERSION,
    )
    with ask_execution_policy(policy):
        butler = await build_butler(
            db_session, weather, requested_date=tomorrow,
            question="根据明天的实际天气给我一套搭配。",
            design_constraints=StylingConstraints(target_date=tomorrow),
        )
        setup = await butler.update_design_brief({})
        assert setup.content["weather_required"] is True
        assert (await butler.validate_outfit({"positions": [1, 2, 3, 4]})).content["valid"] is False
        observed = await butler.get_weather({"place": "City A", "when": "tomorrow"})
        assert ("error" not in observed.content) is available
        result = await butler.validate_outfit({"positions": [1, 2, 3, 4]})
        assert result.content["valid"] is available
        if available:
            assert result.content["weather_checked"] is True
            assert (await butler.validate_outfit({"positions": [1, 2, 3]})).content == {
                "valid": False, "missing_categories": ["outerwear"],
            }


async def test_single_piece_scope_preserves_weather_and_wearability_validation(db_session: AsyncSession) -> None:
    weather = Weather()
    weather.forecasts["Home", TODAY] = reading("Home", 24)
    butler = await build_butler(db_session, weather, question="只推荐一件上衣，不要推荐整套搭配")
    assert butler.single_piece_only
    assert {spec.name for spec in butler.registry.specs} == {"get_weather", "search_wardrobe"}
    single_specs = {spec.name: spec for spec in butler.registry.specs}
    assert single_specs["get_weather"].max_successful_calls == 1
    assert single_specs["search_wardrobe"].max_successful_calls == 1
    observed = await butler.registry.execute("get_weather", {"when": "today"})
    assert observed.content["temperature_c"] == 24
    assert (await butler.validate_outfit({"positions": [1, 2, 3]})).content["error"] == "single_piece_only"
    approved = await butler.resolve_reply("item_advice", [1], tools_completed=True, focus_rejected=False)
    assert approved is not None and len(approved) == 1 and approved[0].category == "top"
    assert await butler.resolve_reply("item_advice", [1, 2], tools_completed=True, focus_rejected=False) is None
    assert await butler.resolve_reply("outfit", [1, 2, 3], tools_completed=True, focus_rejected=False) is None
    assert await butler.resolve_reply("general", [], tools_completed=True, focus_rejected=False) == []
    # The same explicit wording never removes verification from an active design.
    design = await build_butler(db_session, None, question="只推荐一件上衣",
                                design_constraints=StylingConstraints())
    assert not design.single_piece_only
    assert {spec.name for spec in design.registry.specs} == {
        "update_design_brief", "get_weather", "search_wardrobe", "validate_outfit",
    }
    design_specs = {spec.name: spec for spec in design.registry.specs}
    assert design_specs["update_design_brief"].max_successful_calls == 1
    assert all(
        spec.max_successful_calls is None
        for name, spec in design_specs.items() if name != "update_design_brief"
    )


async def test_design_search_and_validation_share_season_without_hiding_inventory(db_session: AsyncSession) -> None:
    question = "给我搭一套适合散步的衣服"
    policy = AskExecutionPolicy(
        "qwen", "fixture", "auto", "test", 1, 6, 20000, 1000, 20, SELF_CORRECTION_POLICY_VERSION,
    )
    with ask_execution_policy(policy):
        butler = await build_butler(db_session, None, question=question, design_constraints=StylingConstraints())
        butler.optional_design = True
        shoe = await db_session.get(WardrobeItem, butler.item_ids[2])
        assert shoe is not None
        shoe.season_tags = {"tags": ["summer"]}
        await db_session.commit()
        assert isinstance(db_session.bind, AsyncConnection)
        await db_session.bind.commit()
        inventory = await butler.search_wardrobe({"category": "shoes"})
        assert len(inventory.content["items"]) == 1
        setup = await butler.update_design_brief({"evidence_text": question, "scene": "casual"})
        assert setup.content["updated"]
        filtered = await butler.search_wardrobe({"category": "shoes"})
        assert filtered.content["items"] == [] and filtered.content["target_season"] == "winter"
        invalid = await butler.validate_outfit({"positions": [1, 2, 3]})
        assert invalid.content["valid"] is False and invalid.content["out_of_season_positions"] == [3]
        assert await butler.resolve_reply("outfit", [1, 2, 3], tools_completed=True, focus_rejected=False) is None
        partial = await butler.partial_advice()
        assert partial and [item.category for item in partial[0]] == ["top", "bottom"] and "shoes" in partial[1]
        butler.excluded_ids.add(butler.item_ids[1])
        assert await butler.partial_advice() is None
