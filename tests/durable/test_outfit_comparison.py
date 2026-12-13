"""Comparison follows the final verified outfit across the durable ledger."""

import asyncio
import json
from collections.abc import Sequence
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.plugin import AidrobePlugin
from app.application.ports.llm import LlmAnswer, ToolAskAnswer, ToolExecutor, ToolSpec
from app.config.settings import get_settings
from app.infrastructure.durable.database import ask_database_lanes
from app.infrastructure.durable.ledger import PendingEvent, append, materialize_snapshot, read_page
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.user import UserSettings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from tests.durable.test_runtime_effects import _admit


class ComparisonLlm:
    def __init__(self, factory, ref, white_id, scenario):
        self.factory = factory
        self.ref = ref
        self.white_id = white_id
        self.scenario = scenario
        self.calls = 0

    async def ask(self, *args, **kwargs) -> LlmAnswer:
        raise AssertionError("comparison must not launch another model request")

    async def polish_reason(self, prompt: str) -> str:
        raise AssertionError("comparison must not request a second explanation")

    async def ask_with_tools(
        self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor, *,
        json_mode: bool = False, max_rounds: int = 5,
    ) -> ToolAskAnswer:
        self.calls += 1
        search = await execute("search_wardrobe", {})
        positions = {(i["category"], i["color_main"]): i["position"] for i in search.content["items"]}
        red, white = positions["top", "red"], positions["top", "white"]
        bottom, shoes = positions["bottom", "green"], positions["shoes", "black"]
        primary = [red, bottom, shoes]
        alternate = [white, bottom, shoes]
        args = {"positions": primary}
        if self.scenario == "invalid_alt":
            args["alternative_positions"] = alternate[:-1]
        elif self.scenario != "single":
            args["alternative_positions"] = alternate
        checked = await execute("validate_outfit", args)
        assert checked.content["valid"] is True
        if self.scenario in {"invalid_alt", "single"}:
            assert "comparison" not in checked.content
        else:
            assert checked.content["alternative"] == {"valid": True, "positions": alternate}
            comparison = checked.content["comparison"]
            assert comparison["other_positions"] == sorted(alternate)
            assert comparison["changes"][0]["first_color"] == "red"
            assert {x["axis"]: x["direction"] for x in comparison["dimensions"]}["color_rule"] == "second"
            # The live pair is visible before the provider returns an answer.
            async with self.factory.begin() as session:
                frames = await read_page(session, UUID(self.ref.tenant_id), self.ref.thread_id, 0)
                stages = [f.payload.get("content", {}).get("stage") for f in frames
                          if isinstance(f.payload.get("content"), dict)]
                assert "candidate_comparison" in stages
                assert "selected_comparison" not in stages
        if self.scenario == "invalid_alt":
            assert checked.content["alternative"]["valid"] is False
        if self.scenario == "stale_alt":
            async with self.factory.begin() as session:
                await session.execute(text("UPDATE wardrobe_items SET status='dirty' WHERE id=:id"),
                                      {"id": self.white_id})
        selected = alternate if self.scenario == "choose_alt" else primary
        if self.scenario == "unverified":
            selected = [red, white, shoes]
        return ToolAskAnswer(json.dumps({
            "answer": "A complete outfit from your wardrobe.",
            "reply_kind": "outfit", "referenced_items": selected,
        }), 10, rounds=2)


@pytest.mark.parametrize("scenario", ["choose_alt", "invalid_alt", "stale_alt", "unverified", "single"])
async def test_comparison_uses_actual_choice_and_never_claims_an_unverified_result(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    settings = get_settings()
    for name, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_TOOLS": True,
        "ENABLE_ASK_STRUCTURED_OUTPUT": True, "ENABLE_ASK_CONVERSATIONS": True,
        "ENABLE_DESIGNER_SESSIONS": False, "ENABLE_PREFERENCE_MEMORY": False,
        "ENABLE_COST_GUARD": False, "LLM_PROVIDER": "qwen",
        "DURABLE_CANONICAL_ANSWER_STREAM_ENABLED": True,
    }.items():
        monkeypatch.setattr(settings, name, value)
    engine = create_async_engine(postgres_url, pool_size=1, max_overflow=0, pool_timeout=2)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with ask_database_lanes(settings.model_copy(update={
            "DATABASE_URL": postgres_url, "DURABLE_ASK_DECISION_CONNECTIONS": 1,
            "DURABLE_ASK_EVIDENCE_CONNECTIONS": 1,
        })) as lanes:
            ref = await _admit(factory)
            owner = UUID(ref.tenant_id)
            red, white, bottom, shoes = [uuid4() for _ in range(4)]
            async with factory.begin() as session:
                session.add(UserSettings(user_id=owner, timezone="UTC", locale="en"))
                for item_id, category, color, fit in (
                    (red, "top", "red", "slim"), (white, "top", "white", "regular"),
                    (bottom, "bottom", "green", "straight"), (shoes, "shoes", "black", "regular"),
                ):
                    session.add(WardrobeItem(
                        id=item_id, user_id=owner, title="Private title", category=category,
                        color_main=color, fit_intent=fit, fit_status="fits_well", formality_score=50,
                        style_tags=["minimal"], season_tags={"tags": ["all_season"]},
                    ))
            llm = ComparisonLlm(factory, ref, white, scenario)
            runtime = RuntimeActivities(
                factory, AidrobePlugin(lambda: llm, lambda: None),
                decision_factory=lanes.decision, evidence_factory=lanes.evidence, decision_concurrency=1,
            )
            env = ActivityEnvironment()
            async with asyncio.timeout(15):
                assert await env.run(runtime.prepare, ref) == "ready"
                assert await env.run(runtime.decide, ref) == "committed"
                assert await env.run(runtime.decide, ref) == "committed"
            assert llm.calls == 1
            async with runtime.transaction(ref) as session:
                frames = await read_page(session, owner, ref.thread_id, 0)
                live = [
                    f for f in frames if f.payload.get("messageId") == f"{ref.run_id}/activity/candidate_comparison"
                ]
                final = [
                    f for f in frames if f.payload.get("messageId") == f"{ref.run_id}/activity/selected_comparison"
                ]
                assert len(live) == int(scenario not in {"invalid_alt", "single"})
                assert len(final) == int(scenario == "choose_alt")
                state = next(f for f in frames if f.payload["type"] == "STATE_SNAPSHOT")
                actual = set(state.payload["snapshot"]["aidrobe"]["item_ids"])
                expected = set() if scenario == "unverified" else {
                    str(white if scenario == "choose_alt" else red), str(bottom), str(shoes),
                }
                assert actual == expected
                if final:
                    fact = final[0]
                    assert fact.seq_id == state.seq_id + 1
                    assert fact.domain_commit_id == state.domain_commit_id
                    assert fact.payload["content"]["changes"][0]["first_color"] == "white"
                    assert fact.payload["content"]["changes"][0]["second_color"] == "red"
                    assert "other_positions" not in json.dumps(fact.payload)
                    assert str(white) not in json.dumps(fact.payload)
                    assert "Private title" not in json.dumps(fact.payload)
                    with pytest.raises(ValueError, match="same batch"):
                        await append(session, owner, ref.thread_id, PendingEvent(
                            ref.run_id, fact.payload, fact.domain_commit_id,
                        ))
                snapshot = await materialize_snapshot(session, owner, ref.thread_id)
                activities = snapshot["recovery_projection"]["runs"][ref.run_id]["activities"]
                assert (f"{ref.run_id}/activity/selected_comparison" in activities) == bool(final)
    finally:
        await engine.dispose()
