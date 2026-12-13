"""Real Durable admission and business use of private text reference parts."""

import base64
import json
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import LlmAnswer
from app.config.settings import get_settings
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.ledger import read_page, set_tenant
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.persistence.models.user import User


async def test_material_is_used_in_same_run_without_learning_or_public_raw_content(postgres_url, monkeypatch):
    settings = get_settings()
    for key, value in {
        "ENABLE_ASK_AIDROBE": True, "ENABLE_ASK_STRUCTURED_OUTPUT": True,
        "ENABLE_ASK_CONVERSATIONS": True, "ENABLE_ASK_TOOLS": False,
        "ENABLE_DURABLE_ASK_TEXT_MATERIALS": True, "ENABLE_COST_GUARD": False,
        "ENABLE_DESIGNER_SESSIONS": False, "ENABLE_PREFERENCE_MEMORY": True, "LLM_PROVIDER": "qwen",
    }.items():
        monkeypatch.setattr(settings, key, value)
    owner, thread, run = uuid4(), str(uuid4()), str(uuid4())
    question = "Please use the document to suggest an outfit."
    sentinel = "PRIVATE_DOCUMENT_SENTINEL: dress code is business formal."
    calls = []

    class Provider:
        async def ask(self, system_prompt, user_question, *, json_mode=False):
            calls.append((system_prompt, user_question))
            assert sentinel in system_prompt and user_question == question
            return LlmAnswer(json.dumps({
                "answer": "Choose formal clothing.", "reply_kind": "general", "referenced_items": [],
                "stated_preferences": [{"type": "color", "value": "red", "polarity": "positive",
                                        "evidence_text": question}],
            }), 12)

        async def polish_reason(self, prompt):
            raise AssertionError("No extra provider call for material extraction")

    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            await admit(db, owner, thread, {
                "threadId": thread, "runId": run, "messages": [{
                    "id": "m", "role": "user", "content": [
                        {"type": "text", "text": question},
                        {"type": "document", "source": {"type": "data", "mimeType": "text/plain",
                                                       "value": base64.b64encode(sentinel.encode()).decode()}},
                    ],
                }],
            }, [], "material-test", register_thread=True)
            workflow = await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": run})
        ref = RunRef(str(owner), thread, run, workflow, 0)
        runtime = RuntimeActivities(factory, AidrobePlugin(Provider, lambda: None))
        env = ActivityEnvironment()
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.decide, ref) == "committed"
        assert len(calls) == 1
        async with factory.begin() as db:
            await set_tenant(db, owner)
            frames = await read_page(db, UUID(ref.tenant_id), thread, 0)
            assert sentinel not in json.dumps([f.payload for f in frames])
            assert any(f.payload.get("content") == {"stage": "materials_prepared", "count": 1} for f in frames)
            saved = (await db.execute(text("""
                SELECT question,context FROM ask_sessions WHERE user_id=:owner
            """), {"owner": owner})).mappings().one()
            assert saved["question"] == question
            assert len(saved["context"]["material_references"]) == 1
            assert sentinel not in json.dumps(saved["context"])
            assert await db.scalar(text("""
                SELECT count(*) FROM user_preference_memory WHERE user_id=:owner
            """), {"owner": owner}) == 0
            assert await db.scalar(text("""
                SELECT metadata->>'reference_context_used' FROM ask_messages
                WHERE user_id=:owner AND role='assistant'
            """), {"owner": owner}) == "true"
    finally:
        await engine.dispose()
