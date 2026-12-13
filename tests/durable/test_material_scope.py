"""Persistent Designer references, using only owned confirmed input and receipts."""

import json
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.ask.design_types import StylingConstraints
from app.application.ask.material_scope import current_deferred_material_prompt
from app.application.ask.materials import MaterialInputError
from app.application.durable.control import Refusal
from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import ToolAskAnswer, ToolExecutor, ToolSpec
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit, thread_record
from app.infrastructure.durable.ledger import read_page, set_tenant
from app.infrastructure.durable.material_scope import (
    load_retained_materials,
    material_history,
    revoke_material_input,
    source_pointer,
)
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.ask_conversation import AskConversation
from app.infrastructure.persistence.models.user import User
from app.infrastructure.persistence.models.wardrobe import WardrobeItem
from app.infrastructure.vision.qwen_vision import QwenVision
from tests.unit.test_ask_image_materials import image_part, photo_bytes, second_visual_observation, visual_observation
from tests.unit.test_ask_text_materials import document


@pytest.mark.parametrize("multi", [False, True])
async def test_designer_retains_reuses_replaces_and_clears_references_without_paid_vision_replay(
    postgres_url, monkeypatch, multi,
):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True,
        "ENABLE_ASK_CONVERSATIONS": True, "ENABLE_ASK_TOOLS": True,
        "ENABLE_DURABLE_ASK_TEXT_MATERIALS": True, "ENABLE_DURABLE_ASK_MATERIAL_SCOPE": True,
        "ENABLE_DURABLE_ASK_IMAGE_MATERIALS": True, "ENABLE_COST_GUARD": False,
        "ENABLE_DURABLE_ASK_MULTI_IMAGE_MATERIALS": multi,
        "ENABLE_DESIGNER_SESSIONS": True, "ENABLE_PREFERENCE_MEMORY": True,
        "LLM_PROVIDER": "qwen", "VISION_PROVIDER": "qwen", "QWEN_API_KEY": "fixture",
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, conversation_id, thread = uuid4(), uuid4(), str(uuid4())
    vision_calls: list[bytes] = []
    prompts: list[str] = []
    first_fact = "PRIVATE_SOURCE_ONE"
    second_fact = "PRIVATE_SOURCE_TWO"

    async def observe(self, jpeg):
        vision_calls.append(jpeg)
        return (second_visual_observation() if len(vision_calls) == 2 else visual_observation()), 321

    monkeypatch.setattr(QwenVision, "analyze_ask_reference", observe)

    class Designer:
        async def ask(self, system_prompt, question, *, json_mode=False):
            raise AssertionError("Designer must use the existing tools")

        async def polish_reason(self, prompt):
            return ""

        async def ask_with_tools(
            self, system_prompt: str, question: str, tools: Sequence[ToolSpec], execute: ToolExecutor,
            *, json_mode: bool = False, max_rounds: int = 5,
        ) -> ToolAskAnswer:
            assert json_mode
            assert first_fact not in system_prompt and second_fact not in system_prompt
            assert "Design session:" in system_prompt
            brief = await execute("update_design_brief", {"evidence_text": question})
            assert brief.content["updated"] is True
            prompts.append(current_deferred_material_prompt())
            search = await execute("search_wardrobe", {})
            positions = {item["category"]: item["position"] for item in search.content["items"]}
            chosen = [positions["top"], positions["bottom"], positions["shoes"]]
            checked = await execute("validate_outfit", {"positions": chosen})
            assert checked.content["valid"] is True, checked.content
            return ToolAskAnswer(
                text=json.dumps({"answer": "A checked indoor outfit.", "reply_kind": "outfit",
                                 "referenced_items": chosen}),
                tokens_used=31, rounds=3,
            )

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = RuntimeActivities(factory, AidrobePlugin(Designer, lambda: None))
    env = ActivityEnvironment()
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            db.add(AskConversation(
                id=conversation_id, user_id=owner, styling_revision=1,
                design_constraints=StylingConstraints(goal="User goal", scene="casual").model_dump(mode="json"),
            ))
            for category, color in (("top", "white"), ("bottom", "black"), ("shoes", "white")):
                db.add(WardrobeItem(
                    user_id=owner, title=f"{color} {category}", category=category, color_main=color,
                    status="wearable", fit_status="unknown", season_tags={"tags": ["all_season"]},
                    formality_score=30,
                ))

        async def submit(mode, expected, parts=(), *, target_thread=thread, revision=None):
            run = str(uuid4())
            question = (
                "请沿用这段设计，把整套穿搭调整得更简洁。"
                if not prompts else "保留现在这三件衣物，再补充室内通勤的注意事项。"
            )
            content: Any = question
            if parts:
                content = [{"type": "text", "text": question}, *parts]
            payload = {
                "threadId": target_thread, "runId": run,
                "messages": [{"id": "m", "role": "user", "content": content}],
                "forwardedProps": {"aidrobe_material_scope": {
                    "version": 1, "mode": mode, "expected_source": expected,
                }},
            }
            async with factory.begin() as db:
                await set_tenant(db, owner)
                rev = revision if revision is not None else await db.scalar(text("""
                    SELECT styling_revision FROM ask_conversations WHERE id=:conv
                """), {"conv": conversation_id})
                await admit(db, owner, target_thread, payload, [{
                    "aggregate_type": "ask_conversation", "aggregate_id": str(conversation_id),
                    "expected_revision": rev,
                }], run, register_thread=True)
                workflow = await db.scalar(text("""
                    SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
                """), {"owner": owner, "run": run})
            return RunRef(str(owner), target_thread, run, workflow, 0)

        async def finish(ref):
            assert await env.run(runtime.prepare, ref) == "ready"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.decide, ref) == "committed"
            assert await env.run(runtime.narrate, ref) == "committed"
            assert await env.run(runtime.settle, ref, "committed") == "completed"

        parts = [document(first_fact.encode()), image_part(photo_bytes())]
        if multi:
            parts.append(image_part(photo_bytes(color="white")))
        first = await submit("retain", None, parts)
        await finish(first)
        assert first_fact in prompts[-1] and "navy" in prompts[-1]
        assert len(vision_calls) == (2 if multi else 1)
        async with runtime.transaction(first) as db:
            retained = await load_retained_materials(db, owner, thread, first.run_id)
            assert retained.public_summary() == {
                "source_run_id": first.run_id, "available": True, "count": 3 if multi else 2,
                "image_count": 2 if multi else 1,
            }
            assert len(retained.observations) == (2 if multi else 1)
            if multi:
                assert {tuple(value.palette) for value in retained.observations.values()} == {
                    ("navy", "beige"), ("white", "navy"),
                }
        with pytest.raises(Refusal) as cross_thread:
            await submit("reuse", first.run_id, target_thread=str(uuid4()))
        assert cross_thread.value.code == "material_scope_conflict"

        second = await submit("reuse", first.run_id)
        await finish(second)
        assert first_fact in prompts[-1] and "navy" in prompts[-1]
        if multi:
            assert "jeans" in prompts[-1] and '"source_numbers":[2,3]' in prompts[-1]
        assert len(vision_calls) == (2 if multi else 1)
        async with runtime.transaction(second) as db:
            assert await source_pointer(db, owner, thread) == (first.run_id, first.run_id)
            frames = await read_page(db, owner, thread, 0)
            assert any(frame.run_id == second.run_id and frame.payload.get("content", {}).get("reused") is True
                       for frame in frames if isinstance(frame.payload.get("content"), dict))
            assert first_fact not in json.dumps([frame.payload for frame in frames])
            receipts = await db.scalar(text("""
                SELECT count(*) FROM agent_provider_requests
                WHERE tenant_id=:owner AND run_id=:run AND operation='material_vision'
            """), {"owner": owner, "run": second.run_id})
            assert receipts == 0

        if multi:
            async with runtime.transaction(second) as db:
                await db.execute(text("""
                    UPDATE agent_provider_requests SET material_observation_sha256=decode(repeat('00',32),'hex')
                    WHERE tenant_id=:owner AND run_id=:run AND operation='material_vision'
                """), {"owner": owner, "run": first.run_id})
            with pytest.raises(Refusal) as corrupt:
                await submit("reuse", first.run_id)
            assert corrupt.value.code == "material_scope_unavailable"

        replacement = await submit("retain", first.run_id, [document(second_fact.encode())])
        await finish(replacement)
        assert second_fact in prompts[-1] and first_fact not in prompts[-1]
        async with runtime.transaction(replacement) as db:
            await thread_record(db, owner, thread, lock=True)
            history = await material_history(db, owner, thread)
            assert [source["input_run_id"] for source in history["sources"]] == [replacement.run_id, first.run_id]
            assert first_fact not in json.dumps(history) and second_fact not in json.dumps(history)
            assert history["sources"][0]["is_current"] is True
            receipt = await revoke_material_input(db, owner, thread, first.run_id)
            assert receipt == {"input_run_id": first.run_id, "revoked": True, "source_run_id": replacement.run_id}
            assert await revoke_material_input(db, owner, thread, first.run_id) == receipt
            assert (await material_history(db, owner, thread))["sources"][1]["state"] == "revoked"

        with pytest.raises(Refusal) as stale:
            await submit("reuse", first.run_id)
        assert stale.value.code == "material_scope_conflict"
        clear = await submit("clear", replacement.run_id)
        await finish(clear)
        assert prompts[-1] == ""
        async with runtime.transaction(clear) as db:
            assert await source_pointer(db, owner, thread) is None
            with pytest.raises(MaterialInputError):
                await load_retained_materials(db, owner, thread, replacement.run_id)
            answers = (await db.execute(text("""
                SELECT context,item_refs,tokens_used FROM ask_sessions WHERE user_id=:owner ORDER BY created_at
            """), {"owner": owner})).mappings().all()
            assert len(answers) == 4
            assert all(len(answer["item_refs"]) == 3 for answer in answers)
            assert answers[0]["tokens_used"] == (673 if multi else 352) and answers[1]["tokens_used"] == 31
            assert all(not answer["context"].get("tool_trace") for answer in answers[:3])
            assert all(first_fact not in json.dumps(answer["context"]) for answer in answers)
            assert all(second_fact not in json.dumps(answer["context"]) for answer in answers)
            assert await db.scalar(text("""
                SELECT count(*) FROM user_preference_memory WHERE user_id=:owner
            """), {"owner": owner}) == 0

        fresh = await submit("retain", None, [document(second_fact.encode())])
        await finish(fresh)
        async with runtime.transaction(fresh) as db:
            await db.execute(text("UPDATE users SET memory_context_reset_at=now() WHERE id=:owner"), {"owner": owner})
        with pytest.raises(Refusal) as revoked:
            await submit("reuse", fresh.run_id)
        assert revoked.value.code == "material_scope_unavailable"
        async with runtime.transaction(fresh) as db:
            await thread_record(db, owner, thread, lock=True)
            history = await material_history(db, owner, thread)
            assert history["sources"][0]["state"] == "reset"
            before = await db.scalar(text("SELECT count(*) FROM agent_runs WHERE tenant_id=:owner"), {"owner": owner})
            receipt = await revoke_material_input(db, owner, thread, fresh.run_id)
            assert receipt["revoked"] and receipt["source_run_id"] is None
            assert await source_pointer(db, owner, thread) is None
            assert await db.scalar(text("SELECT count(*) FROM agent_runs WHERE tenant_id=:owner"),
                                   {"owner": owner}) == before
            assert await db.scalar(text("""
                SELECT count(*) FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner}) == 5
            with pytest.raises(MaterialInputError):
                await load_retained_materials(db, owner, thread, fresh.run_id)

        assert len(vision_calls) == (2 if multi else 1)
        assert len(prompts) == 5
    finally:
        await engine.dispose()
