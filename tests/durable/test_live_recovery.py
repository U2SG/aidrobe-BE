"""Opt-in GitHub integration. Subprocesses exit at deterministic acknowledgement boundaries."""

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio import activity
from temporalio.client import Client
from temporalio.worker import Worker

from app.application.durable.plugin import AidrobePlugin
from app.application.durable.runtime import RunRef
from app.application.ports.llm import LlmAnswer
from app.config.settings import get_settings
from app.infrastructure.durable import delivery
from app.infrastructure.durable.control import admit, cancel, thread_record
from app.infrastructure.durable.domain_inbox import ingest_receipt
from app.infrastructure.durable.domain_sync import ensure_sync_run
from app.infrastructure.durable.ledger import LedgerEvent, materialize_snapshot
from app.infrastructure.durable.observation_workflow import ObservationWorkflow
from app.infrastructure.durable.observations import ObservationActivities
from app.infrastructure.durable.run_reconciliation import describe, reconcile
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.durable.runtime_commands import TemporalEngine, dispatch_command
from app.infrastructure.durable.workflow import DecisionWorkflow, RunWorkflow
from app.infrastructure.persistence.models.user import User
from app.infrastructure.persistence.models.wardrobe import WardrobeItem

pytestmark = pytest.mark.skipif(os.getenv("LIVE_DURABLE_RECOVERY") != "1", reason="requires dedicated CI services")


async def _admission_boundary() -> None:
    from app.main import create_app

    thread, run, owner = (os.environ[key] for key in ("TEST_THREAD", "TEST_RUN", "TEST_OWNER"))
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver",
                                 headers={"X-User-Id": owner}) as client:
        created = await client.post("/platform/v1/threads", json={"thread_id": thread})
        assert created.status_code == 201, created.text
        accepted = await client.post(f"/platform/v1/threads/{thread}/runs", headers={"Idempotency-Key": "recovery"},
                                     json={"input": {"threadId": thread, "runId": run, "protocolVersion": "1.0",
                                                     "messages": [{"id": "m", "role": "user", "content": "衣橱"}]},
                                           "execution": {}})
        assert accepted.status_code == 202, accepted.text
        os._exit(85)


async def _worker_boundary() -> None:
    from app.infrastructure.persistence.session import AsyncSessionLocal

    client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
    activities = RuntimeActivities(AsyncSessionLocal)

    @activity.defn(name="durable.prepare.v1")
    async def die_after_checkpoint(ref: RunRef) -> str:
        result = await activities.prepare(ref)
        assert result == "ready"
        os._exit(86)

    async with Worker(client, task_queue=os.environ["TEMPORAL_TASK_QUEUE"], workflows=[RunWorkflow, DecisionWorkflow],
                      activities=[die_after_checkpoint, activities.decide, activities.narrate, activities.settle]):
        await asyncio.Event().wait()


async def _decision_boundary() -> None:
    from app.infrastructure.persistence.session import AsyncSessionLocal

    class FixtureProvider:
        async def ask(self, system_prompt, question, *, json_mode=False):
            assert json_mode
            return LlmAnswer('{"answer":"Wear the verified top.","referenced_items":[1]}', 14)

    client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
    runtime = RuntimeActivities(AsyncSessionLocal, AidrobePlugin(FixtureProvider, lambda: None))

    @activity.defn(name="durable.decide.v1")
    async def die_after_domain_commit(ref: RunRef) -> str:
        result = await runtime.decide(ref)
        assert result == "committed"
        os._exit(87)

    async with Worker(client, task_queue=os.environ["TEMPORAL_TASK_QUEUE"], workflows=[RunWorkflow, DecisionWorkflow],
                      activities=[runtime.prepare, die_after_domain_commit, runtime.narrate, runtime.settle]):
        await asyncio.Event().wait()


async def _crash(mode: str, env: dict[str, str], code: int) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tests.durable.test_live_recovery", mode, env=env,
    )
    try:
        async with asyncio.timeout(75):
            assert await process.wait() == code
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _collect(stream: AsyncIterator[LedgerEvent], count: int) -> list[int]:
    async with asyncio.timeout(10):
        return [(await anext(stream)).seq_id for _ in range(count)]


async def _until_terminal(stream: AsyncIterator[LedgerEvent]) -> list[int]:
    ids = []
    async with asyncio.timeout(175):
        async for event in stream:
            ids.append(event.seq_id)
            if event.payload["type"] in {"RUN_FINISHED", "RUN_ERROR"}:
                return ids
    raise AssertionError("unterminated Run")


@pytest.mark.parametrize("boundary", ["prepare", "domain_commit"])
async def test_process_loss_through_real_delivery_and_execution(postgres_url: str, boundary: str, monkeypatch) -> None:
    owner = uuid4()
    thread = "thread-" + owner.hex
    run = "run-" + owner.hex
    queue = "recovery-" + owner.hex
    item = uuid4()
    env = {**os.environ, "DATABASE_URL": postgres_url, "APP_ENV": "test", "TEST_OWNER": str(owner),
           "TEST_THREAD": thread, "TEST_RUN": run, "TEMPORAL_TASK_QUEUE": queue, "ENABLE_ASK_AIDROBE": "true",
           "LLM_PROVIDER": "qwen", "ENABLE_ASK_STRUCTURED_OUTPUT": "true", "ENABLE_ASK_TOOLS": "false"}
    # The replacement has no model configured. Only the committed receipt can
    # carry the successful case through to the verified narrative.
    monkeypatch.setattr(get_settings(), "LLM_PROVIDER", "none")
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
    stream = delivery.subscribe(factory, redis, owner, thread, 0)
    receiver = None
    try:
        # D-01 / D-05. The admitting API process is gone before either dispatcher has run.
        await _crash("admit", env, 85)
        async with factory.begin() as db:
            workflow, generation = (await db.execute(text("""
                SELECT r.workflow_id,t.thread_generation
                FROM agent_runs r JOIN agent_threads t USING(tenant_id,thread_id)
                WHERE r.tenant_id=:owner AND r.run_id=:run
            """), {"owner": owner, "run": run})).one()
            if boundary == "domain_commit":
                db.add(WardrobeItem(id=item, user_id=owner, title="Verified top", category="top", color_main="blue"))
        key = delivery.stream_key(owner, thread, generation)
        assert await _collect(stream, 1) == [1]
        assert await redis.xlen(key) == 0
        # Subscribe at H=1 before either worker produces its first activity.
        receiver = asyncio.create_task(_until_terminal(stream))
        assert await dispatch_command(factory, TemporalEngine(client, queue))
        # D-06. Redis receives the event, PostgreSQL receives no acknowledgement from this claimant.
        abandoned = await delivery._claim(factory, "lost-dispatcher", owner)
        assert abandoned and abandoned.seq_id == 1
        await delivery._publish(redis, abandoned)
        # D-02/D-03. Kill the worker after its selected PostgreSQL commit, before Temporal receives completion.
        if boundary == "domain_commit":
            await _crash("decision", env, 87)
        else:
            await _crash("worker", env, 86)
        activities = RuntimeActivities(factory)
        async with Worker(client, task_queue=queue, workflows=[RunWorkflow, DecisionWorkflow],
                          activities=[activities.prepare, activities.decide, activities.narrate, activities.settle]):
            async with asyncio.timeout(120):
                status = await client.get_workflow_handle(workflow).result()
                assert status == ("completed" if boundary == "domain_commit" else "failed")
        comparison = await reconcile(factory, lambda workflow_id: describe(client, workflow_id), owner, thread, run)
        assert comparison.action == "consistent"
        async with factory() as db:
            row = (await db.execute(text("""
                SELECT t.latest_seq_id,r.outcome_code FROM agent_threads t JOIN agent_runs r USING (tenant_id,thread_id)
                WHERE t.tenant_id=:owner AND t.thread_id=:thread AND r.run_id=:run
            """), {"owner": owner, "thread": thread, "run": run})).one()
            high = int(row.latest_seq_id)
            success = boundary == "domain_commit"
            assert row.outcome_code == ("committed" if success else "capability_unavailable")
            assert await db.scalar(text("SELECT count(*) FROM agent_checkpoints WHERE tenant_id=:owner"),
                                   {"owner": owner}) == (2 if success else 1)
            assert await db.scalar(text("SELECT count(*) FROM ask_sessions WHERE user_id=:owner"),
                                   {"owner": owner}) == int(success)
            if success:
                assert await db.scalar(text("""
                    SELECT attempt FROM agent_tool_executions WHERE tenant_id=:owner AND status='completed'
                """), {"owner": owner}) == 1
            assert await db.scalar(text("SELECT count(*) FROM agent_event_log WHERE tenant_id=:owner "
                                        "AND event_type='SUBAGENT_STARTED'"), {"owner": owner}) == 1
        # D-08 / D-09. Catch-up crosses active Redis publications, then the entire disposable stream disappears.
        async with asyncio.timeout(25):
            for _ in range(high):
                while not await delivery.dispatch_one(factory, redis, "replacement", tenant_id=owner):
                    await asyncio.sleep(0.1)
        assert await receiver == list(range(2, high + 1))
        assert await redis.xlen(key) == high
        await redis.delete(key)
        reconnect = delivery.subscribe(factory, redis, owner, thread, 0)
        try:
            assert await _collect(reconnect, high) == list(range(1, high + 1))
        finally:
            await reconnect.aclose()
        async with factory.begin() as db:
            snapshot = await materialize_snapshot(db, owner, thread)
            assert snapshot["through_seq_id"] == high
            assert snapshot["recovery_projection"]["runs"][run]["status"] == status
            if success:
                assert snapshot["state_projection"]["aidrobe"]["item_ids"] == [str(item)]
                assert snapshot["state_projection"]["com.example.durable"]["domain_commit"]["status"] == "confirmed"
                assert "蓝色上衣" in snapshot["messages_projection"][-1]["content"]
    finally:
        if receiver is not None:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        await stream.aclose()
        await redis.aclose()
        await engine.dispose()


async def test_domain_sync_worker_closes_confirmed_receipt(postgres_url: str) -> None:
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    owner, commit = uuid4(), uuid4()
    thread, queue = "sync", "sync-" + owner.hex
    client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            generation = (await thread_record(db, owner, thread, create=True))["thread_generation"]
        for status in ("pending_sync", "confirmed"):
            async with factory.begin() as db:
                run = await ensure_sync_run(db, owner, thread, generation, 0, commit, receipt_id=status)
                state = {"aidrobe": {"item_ids": []}, "com.example.durable": {"projection_version": 1,
                         "domain_commit": {"id": str(commit), "status": status, "domain_revisions": []}}}
                await ingest_receipt(db, owner, thread, run, 0, status, state, thread_generation=generation)
        async with factory() as db:
            workflow = await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:tenant AND run_id=:run
            """), {"tenant": owner, "run": run})
        async with Worker(client, task_queue=queue, workflows=[ObservationWorkflow],
                          activities=[ObservationActivities(factory).deliver]), asyncio.timeout(30):
            assert await dispatch_command(factory, TemporalEngine(client, queue), tenant=owner)
            assert await client.get_workflow_handle(workflow).result() == "completed"
        async with factory() as db:
            snapshot = await materialize_snapshot(db, owner, thread)
            assert snapshot["state_projection"]["com.example.durable"]["domain_commit"]["status"] == "confirmed"
            assert snapshot["recovery_projection"]["runs"][run]["status"] == "completed"
            assert await db.scalar(text("SELECT count(*) FROM ask_sessions WHERE user_id=:tenant"),
                                   {"tenant": owner}) == 0
    finally:
        await pg.dispose()


async def test_cancel_signal_reaches_active_child_before_provider_returns(postgres_url: str) -> None:
    entered, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class WaitingPlugin:
        product_code = "aidrobe"

        async def decide(self, *args):
            entered.set()
            try:
                await release.wait()
                raise AssertionError("provider resumed without cancellation")
            finally:
                stopped.set()

    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    owner = uuid4()
    thread, run, queue = "wait", "wait-run", "cancel-" + owner.hex
    client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
    runtime = RuntimeActivities(factory, WaitingPlugin())
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            await admit(db, owner, thread, {"threadId": thread, "runId": run,
                        "messages": [{"id": "msg", "role": "user", "content": "choose a top"}]},
                        [], "admit", register_thread=True)
            workflow = await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:tenant AND run_id=:run
            """), {"tenant": owner, "run": run})
        async with Worker(client, task_queue=queue, workflows=[RunWorkflow, DecisionWorkflow],
                          activities=[runtime.prepare, runtime.decide, runtime.narrate, runtime.settle]):
            try:
                async with asyncio.timeout(55):
                    dispatch = TemporalEngine(client, queue)
                    assert await dispatch_command(factory, dispatch, tenant=owner)
                    await entered.wait()
                    async with factory.begin() as db:
                        await cancel(db, owner, run)
                    assert await dispatch_command(factory, dispatch, tenant=owner)
                    assert await client.get_workflow_handle(workflow).result() == "cancelled"
                    await stopped.wait()
            finally:
                release.set()
        async with factory() as db:
            assert await db.scalar(text("""
                SELECT status FROM agent_tool_executions WHERE tenant_id=:tenant AND run_id=:run
            """), {"tenant": owner, "run": run}) == "manual_review"
    finally:
        await pg.dispose()


if __name__ == "__main__":
    operations = {"admit": _admission_boundary, "worker": _worker_boundary, "decision": _decision_boundary}
    asyncio.run(operations[sys.argv[1]]())
