"""Run-scoped image analysis: actual DB receipts, no imports and no paid replay."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.control import Refusal
from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import LlmAnswer
from app.application.ports.llm_context import record_provider_request_started, record_provider_response_received
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.ledger import read_page, set_tenant
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.user import User
from app.infrastructure.vision.qwen_vision import QwenVision
from tests.unit.test_ask_image_materials import image_part, photo_bytes, second_visual_observation, visual_observation


@pytest.mark.parametrize(("scenario", "multi"), [
    ("success", False), ("recover", False), ("unavailable", False), ("unclear", False), ("disabled", False),
    ("success", True), ("recover", True), ("multi_disabled", True), ("second_unclear", True),
    ("second_unavailable", True),
])
async def test_reference_image_is_analyzed_once_and_is_not_wardrobe_or_memory(
    postgres_url, monkeypatch, scenario, multi,
):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True,
        "ENABLE_ASK_CONVERSATIONS": True, "ENABLE_ASK_TOOLS": False,
        "ENABLE_DURABLE_ASK_TEXT_MATERIALS": True, "ENABLE_COST_GUARD": False,
        "ENABLE_DURABLE_ASK_IMAGE_MATERIALS": scenario != "disabled",
        "ENABLE_DURABLE_ASK_MULTI_IMAGE_MATERIALS": multi and scenario != "multi_disabled",
        "ENABLE_DESIGNER_SESSIONS": False, "ENABLE_PREFERENCE_MEMORY": True,
        "LLM_PROVIDER": "openai", "VISION_PROVIDER": "qwen", "QWEN_API_KEY": "fixture",
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, thread, run = uuid4(), str(uuid4()), str(uuid4())
    question = "Recreate the reference look with my wardrobe for dinner."
    raw = photo_bytes()
    vision_calls = []
    ask_calls = []
    retrievals = []
    result = LlmAnswer(json.dumps({
        "answer": "Use the navy and beige palette for dinner.",
        "reply_kind": "general", "referenced_items": [],
        "stated_preferences": [{"type": "color", "value": "red", "polarity": "positive",
                                "evidence_text": question}],
    }), 12)

    async def observe(self, jpeg):
        vision_calls.append(jpeg)
        assert b"PRIVATE_EXIF_MARKER" not in jpeg
        second = len(vision_calls) == 2
        if scenario == "unavailable" or (second and scenario == "second_unavailable"):
            raise RuntimeError("provider unavailable")
        if scenario == "unclear" or (second and scenario == "second_unclear"):
            return visual_observation().model_copy(update={"confidence": 0.1}), 40
        return (second_visual_observation() if second else visual_observation()), 321

    class Provider:
        async def ask(self, system_prompt, user_question, *, json_mode=False):
            ask_calls.append(system_prompt)
            assert "blazer" in system_prompt and "navy" in system_prompt and "Formal dinner." in system_prompt
            if multi:
                assert "jeans" in system_prompt and '"source_numbers":[2,3]' in system_prompt
            assert user_question == question
            assert "PRIVATE_EXIF_MARKER" not in system_prompt
            if scenario == "recover":
                attempt = uuid4()
                await record_provider_request_started(
                    attempt, provider="openai", model="fixture", operation="ask", client_request_id=str(attempt),
                )
                await record_provider_response_received(
                    attempt, provider_request_id="fixture-req", response_id="fixture-response",
                    response_model="fixture", stored=True, http_status=200, tokens_used=12,
                )
                raise RuntimeError("simulated loss after stored response")
            return result

        async def polish_reason(self, prompt):
            raise AssertionError("unexpected extra model call")

    class Retriever:
        async def retrieve_response(self, response_id, *, expected_model=None):
            retrievals.append(response_id)
            assert response_id == "fixture-response" and expected_model == "fixture"
            return result

    monkeypatch.setattr(QwenVision, "analyze_ask_reference", observe)
    monkeypatch.setattr("app.infrastructure.durable.runtime_activities.llm_response_retriever", lambda _: Retriever())
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
        payload = {
            "threadId": thread, "runId": run, "messages": [{
                "id": "m", "role": "user", "content": [
                    {"type": "text", "text": question},
                    {"type": "document", "source": {
                        "type": "data", "mimeType": "text/plain", "value": "Rm9ybWFsIGRpbm5lci4=",
                    }},
                    image_part(raw),
                    *([image_part(photo_bytes(color="white"))] if multi else []),
                ],
            }],
        }
        if scenario in {"disabled", "multi_disabled"}:
            with pytest.raises(Refusal):
                async with factory.begin() as db:
                    await admit(db, owner, thread, payload, [], "image-material", register_thread=True)
            assert not vision_calls and not ask_calls
            return
        async with factory.begin() as db:
            await admit(db, owner, thread, payload, [], "image-material", register_thread=True)
            workflow = await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": run})
        ref = RunRef(str(owner), thread, run, workflow, 0)
        runtime = RuntimeActivities(factory, AidrobePlugin(Provider, lambda: None))
        env = ActivityEnvironment()
        assert await env.run(runtime.prepare, ref) == "ready"
        if scenario == "recover":
            with pytest.raises(RuntimeError, match="simulated loss"):
                await env.run(runtime.decide, ref)
            assert len(vision_calls) == (2 if multi else 1)
        expected = {
            "unavailable": "material_vision_unavailable", "unclear": "material_vision_unusable",
            "second_unavailable": "material_vision_unavailable", "second_unclear": "material_vision_unusable",
        }.get(scenario, "committed")
        assert await env.run(runtime.decide, ref) == expected
        if expected == "committed":
            assert await env.run(runtime.decide, ref) == "committed"
        else:
            assert await env.run(runtime.settle, ref, expected) == "failed"
        assert len(vision_calls) == (2 if multi else 1)
        assert len(ask_calls) == int(expected == "committed")
        assert len(retrievals) == int(scenario == "recover")
        async with factory.begin() as db:
            await set_tenant(db, owner)
            args = {"owner": owner, "run": run}
            receipts = (await db.execute(text("""
                SELECT status,material_observation,tokens_used FROM agent_provider_requests
                WHERE tenant_id=:owner AND run_id=:run AND operation='material_vision' ORDER BY created_at
            """), args)).mappings().all()
            assert len(receipts) == (2 if multi else 1)
            if multi:
                assert receipts[0]["material_observation"]["palette"] == ["navy", "beige"]
                assert receipts[0]["status"] == ("consumed" if expected == "committed" else "response_received")
            assert receipts[-1]["status"] == {
                "unavailable": "failed", "unclear": "response_received",
                "second_unavailable": "failed", "second_unclear": "response_received",
            }.get(scenario, "consumed")
            frames = await read_page(db, UUID(ref.tenant_id), thread, 0)
            raw_events = json.dumps([f.payload for f in frames])
            assert "PRIVATE_EXIF_MARKER" not in raw_events and image_part(raw)["source"]["value"] not in raw_events
            if expected == "committed":
                stage = "reference_comparison" if multi else "image_observed"
                assert any(f.payload.get("content", {}).get("stage") == stage for f in frames
                           if isinstance(f.payload.get("content"), dict))
                if multi:
                    assert receipts[-1]["material_observation"]["palette"] == ["white", "navy"]
                    comparison = next(f.payload["content"] for f in frames
                                      if isinstance(f.payload.get("content"), dict)
                                      and f.payload["content"].get("stage") == stage)
                    assert [source["number"] for source in comparison["sources"]] == [2, 3]
                    assert comparison["formality_relation"] == "different"
                saved = (await db.execute(text("""
                    SELECT question,context,tokens_used FROM ask_sessions WHERE user_id=:owner
                """), args)).mappings().one()
                assert saved["question"] == question and saved["tokens_used"] == (654 if multi else 333)
                assert len(saved["context"]["material_references"]) == (3 if multi else 2)
                assert "visual_observation" not in json.dumps(saved["context"])
            else:
                assert not any(f.payload.get("content", {}).get("stage") == "reference_comparison" for f in frames
                               if isinstance(f.payload.get("content"), dict))
                assert await db.scalar(text("SELECT count(*) FROM ask_sessions WHERE user_id=:owner"), args) == 0
            for table in ("wardrobe_items", "user_preference_memory"):
                assert await db.scalar(text(f"SELECT count(*) FROM {table} WHERE user_id=:owner"), args) == 0
    finally:
        await engine.dispose()
