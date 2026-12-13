import asyncio
import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from temporalio.testing import ActivityEnvironment

from app.application.durable.control import Refusal
from app.application.durable.plugin import DomainCommitStatus, DomainRejected, VerifiedDecision, digest, encoded
from app.application.durable.runtime import RunRef
from app.application.durable.tools import ASK_TOOL
from app.application.ports.llm import LlmAnswer
from app.application.users.durable_data import erase_durable_data
from app.common import error_codes
from app.common.exceptions import FriendlyException
from app.config.settings import get_settings
from app.infrastructure.durable import runtime_activities
from app.infrastructure.durable.control import admit, cancel, thread_record
from app.infrastructure.durable.ledger import PendingEvent, append, set_tenant
from app.infrastructure.durable.material_scope import revoke_material_input
from app.infrastructure.durable.runtime_activities import RuntimeActivities
from app.infrastructure.durable.runtime_commands import dispatch_command
from app.infrastructure.durable.runtime_effects import reserve_tool_execution
from app.infrastructure.durable.runtime_nodes import read_ask_node, transition_ask_node
from app.infrastructure.persistence.models.user import User
from app.jobs.durable_inspect import InspectionError, inspect


class RecordingEngine:
    def __init__(self):
        self.requests = []

    async def start(self, ref):
        self.requests.append(ref)

    async def cancel(self, workflow_id):
        raise AssertionError(workflow_id)


class CountingPlugin:
    product_code = "aidrobe"

    def __init__(self, *, unknown=False, quota=False):
        self.invocations = 0
        self.unknown = unknown
        self.quota = quota

    async def decide(self, session, ref, principal_id, question, preconditions, execution_id):
        self.invocations += 1
        if self.quota:
            raise FriendlyException(
                error_codes.STATE_CONFLICT, "daily llm_ask quota exhausted", status_code=429,
            )
        if self.unknown:
            raise TimeoutError("test provider accepted a request but dropped the response")
        assert question == "What can I wear?"
        answer_id = str(uuid4())
        revisions = [{"aggregate_type": "ask_session", "aggregate_id": answer_id, "revision": 1}]
        return VerifiedDecision(answer_id, [str(uuid4())], revisions, "en", 12, uuid4(), DomainCommitStatus.CONFIRMED)


async def _run_ref(session: AsyncSession, owner: UUID, thread: str, run: str) -> RunRef:
    workflow = (await session.execute(text("""
        SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND thread_id=:thread AND run_id=:run
    """), {"owner": owner, "thread": thread, "run": run})).scalar_one()
    return RunRef(str(owner), thread, run, workflow, 0)


async def _admit(factory: async_sessionmaker[AsyncSession]) -> RunRef:
    owner = uuid4()
    run, thread = "ask", "thread"
    async with factory.begin() as session:
        session.add(User(id=owner))
        await session.flush()
        await admit(session, owner, thread, {
            "threadId": thread, "runId": run,
            "messages": [{"id": "ask-msg", "role": "user", "content": "What can I wear?"}],
            "tools": [{"name": "ui.focus_garment_slot", "description": "Focus", "parameters": {"type": "object"}}],
        }, [], "example", register_thread=True)
        return await _run_ref(session, owner, thread, run)


async def test_event_and_effect_commit_survive_lost_activity_ack(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    adapter = CountingPlugin()
    runtime = RuntimeActivities(factory, adapter)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        engine = RecordingEngine()
        claims = await asyncio.gather(*(
            dispatch_command(factory, engine, tenant=UUID(ref.tenant_id)) for _ in range(2)
        ))
        assert sorted(claims) == [False, True]
        assert engine.requests == [ref]
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        # Duplicate delivery after the Activity result is lost.
        assert await env.run(runtime.decide, ref) == "committed"
        assert adapter.invocations == 1
        assert await env.run(runtime.narrate, ref) == "committed"
        assert await env.run(runtime.narrate, ref) == "committed"
        assert await env.run(runtime.settle, ref, "committed") == "completed"
        assert await env.run(runtime.settle, ref, "committed") == "completed"
        async with runtime.transaction(ref) as session:
            events = list((await session.execute(text("""
                SELECT payload FROM agent_event_log WHERE tenant_id=:owner AND run_id='ask' ORDER BY seq_id
            """), {"owner": UUID(ref.tenant_id)})).scalars())
            kinds = [event["type"] for event in events]
            assert all(kinds.count(k) == 1 for k in ("STATE_SNAPSHOT", "TEXT_MESSAGE_CONTENT", "RUN_FINISHED"))
            assert kinds.index("STATE_SNAPSHOT") < kinds.index("TEXT_MESSAGE_START")
            child = events[kinds.index("SUBAGENT_STARTED")]["subagentRunId"]
            assert events[kinds.index("STATE_SNAPSHOT")]["subagentRunId"] == child
            pending = events[-1]["outcome"]["pendingToolCallIds"]
            call = await session.scalar(text("""
                SELECT tool_call_id FROM agent_frontend_calls WHERE tenant_id=:owner AND run_id='ask'
            """), {"owner": UUID(ref.tenant_id)})
            assert pending == [call]
    finally:
        await pg.dispose()


async def test_unknown_external_outcome_is_not_reinvoked(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    adapter = CountingPlugin(unknown=True)
    runtime = RuntimeActivities(factory, adapter)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        with pytest.raises(TimeoutError):
            await env.run(runtime.decide, ref)
        assert await env.run(runtime.decide, ref) == "effect_unknown"
        assert await env.run(runtime.settle, ref, "effect_unknown") == "failed"
        assert adapter.invocations == 1
        async with runtime.transaction(ref) as session:
            assert await session.scalar(text("""
                SELECT status FROM agent_tool_executions WHERE tenant_id=:owner AND run_id='ask'
            """), {"owner": UUID(ref.tenant_id)}) == "manual_review"
            node = await read_ask_node(session, ref)
            assert node and node.status == "manual_review"
    finally:
        await pg.dispose()


async def test_quota_rejection_is_known_no_effect_not_manual_review(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    adapter = CountingPlugin(quota=True)
    runtime = RuntimeActivities(factory, adapter)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        # The quota guard is before the provider call, so this is a known
        # rejection rather than an ambiguous external effect.
        assert await env.run(runtime.decide, ref) == "quota_exhausted"
        assert adapter.invocations == 1
        assert await env.run(runtime.settle, ref, "quota_exhausted") == "failed"
        async with runtime.transaction(ref) as session:
            effect = (await session.execute(text("""
                SELECT status,reconciliation_status,last_error
                FROM agent_tool_executions WHERE tenant_id=:owner AND run_id='ask'
            """), {"owner": UUID(ref.tenant_id)})).one()
            assert tuple(effect) == ("failed", "rejected", "quota_exhausted")
            node = await read_ask_node(session, ref)
            assert node and node.status == "failed"
            outcome = await session.scalar(text("""
                SELECT outcome_code FROM agent_runs WHERE tenant_id=:owner AND run_id='ask'
            """), {"owner": UUID(ref.tenant_id)})
            assert outcome == "quota_exhausted"
    finally:
        await pg.dispose()


async def test_timed_out_claim_rolls_back_and_temporal_retry_dispatches_once(postgres_url: str, monkeypatch):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    adapter = CountingPlugin()
    runtime = RuntimeActivities(factory, adapter)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        emit = runtime_activities._emit

        async def lose_claim(*args, **kwargs):
            await emit(*args, **kwargs)
            raise TimeoutError("activity stopped before its dispatch transaction committed")

        with monkeypatch.context() as fault:
            fault.setattr(runtime_activities, "_emit", lose_claim)
            with pytest.raises(TimeoutError):
                await env.run(runtime.decide, ref)
        assert adapter.invocations == 0
        async with runtime.transaction(ref) as db:
            node = await read_ask_node(db, ref)
            assert node and (node.status, node.fence) == ("scheduled", 0)
        env.info = replace(env.info, attempt=2)
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.decide, ref) == "committed"
        assert adapter.invocations == 1
        async with runtime.transaction(ref) as db:
            state = (await db.execute(text("""
                SELECT n.status,n.attempt,n.fencing_token,e.attempt FROM agent_run_nodes n
                JOIN agent_tool_executions e USING (tenant_id,run_id)
                WHERE n.tenant_id=:tenant AND n.run_id=:run AND n.node_key='ask'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).one()
            assert tuple(state) == ("completed", 2, 1, 1)
    finally:
        await pg.dispose()


async def test_node_rejects_wrong_predecessor_duplicate_claim_stale_fence_and_late_result(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    runtime = RuntimeActivities(factory, CountingPlugin())
    try:
        ref = await _admit(factory)
        assert await ActivityEnvironment().run(runtime.prepare, ref) == "ready"
        async with runtime.transaction(ref) as db:
            node = await read_ask_node(db, ref)
            assert node is not None
            with pytest.raises(DomainRejected, match="node_transition_conflict"):
                await transition_ask_node(db, ref, node, "completed", output_ref="early")
            with pytest.raises(DomainRejected, match="node_transition_conflict"):
                await transition_ask_node(db, replace(ref, epoch=ref.epoch + 1), node, "running", attempt=1)
            claim = await transition_ask_node(db, ref, node, "running", attempt=1)
            with pytest.raises(DomainRejected, match="node_transition_conflict"):
                await transition_ask_node(db, ref, node, "running", attempt=2)
            with pytest.raises(DomainRejected, match="node_transition_conflict"):
                await transition_ask_node(db, ref, replace(claim, fence=node.fence), "completed", output_ref="stale")
            cancelling = await transition_ask_node(db, ref, claim, "cancel_requested")
            cancelled = await transition_ask_node(db, ref, cancelling, "cancelled")
            with pytest.raises(DomainRejected, match="node_transition_conflict"):
                await transition_ask_node(db, ref, claim, "completed", output_ref="late")
            with pytest.raises(DomainRejected, match="node_transition_conflict"):
                await transition_ask_node(db, ref, cancelled, "running", attempt=2)
            assert await read_ask_node(db, ref) == cancelled
    finally:
        await pg.dispose()


async def test_settlement_requires_completed_node_before_publishing_success(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    runtime = RuntimeActivities(factory, CountingPlugin())
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.settle, ref, "committed") == "failed"
        async with runtime.transaction(ref) as db:
            node = await read_ask_node(db, ref)
            assert node and node.status == "failed"
            terminal = (await db.execute(text("""
                SELECT payload FROM agent_event_log WHERE tenant_id=:tenant AND run_id=:run
                AND event_type IN ('RUN_ERROR','RUN_FINISHED')
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).scalar_one()
            assert terminal["type"] == "RUN_ERROR" and terminal["code"] == "node_transition_conflict"
    finally:
        await pg.dispose()


async def test_settle_recovers_committed_decision_after_last_activity_attempt(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    adapter = CountingPlugin()
    runtime = RuntimeActivities(factory, adapter)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        # Temporal exhausted child attempts after the commit, before reporting
        # the decision or scheduling a Narrative Activity.
        assert await env.run(runtime.settle, ref, "execution_failed") == "completed"
        assert await env.run(runtime.settle, ref, "execution_failed") == "completed"
        assert adapter.invocations == 1
        async with runtime.transaction(ref) as db:
            assert await db.scalar(text("""
                SELECT count(*) FROM agent_event_log WHERE tenant_id=:tenant AND run_id=:run
                AND event_type IN ('STATE_SNAPSHOT','TEXT_MESSAGE_END','RUN_FINISHED')
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id}) == 3
    finally:
        await pg.dispose()


async def test_erased_run_cannot_act_on_reused_protocol_identifiers(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    adapter = CountingPlugin()
    runtime = RuntimeActivities(factory, adapter)
    env = ActivityEnvironment()
    try:
        original = await _admit(factory)
        owner = UUID(original.tenant_id)
        assert await env.run(runtime.prepare, original) == "ready"
        async with runtime.transaction(original) as session:
            await erase_durable_data(session, owner)
        async with runtime.transaction(original) as session:
            await admit(session, owner, original.thread_id, {
                "threadId": original.thread_id, "runId": original.run_id,
                "messages": [{"id": "m", "role": "user", "content": "What can I wear?"}],
            }, [], "new", register_thread=True)
            new = await _run_ref(session, owner, original.thread_id, original.run_id)
        assert new.workflow_id != original.workflow_id
        assert await env.run(runtime.prepare, original) == "retired"
        assert await env.run(runtime.decide, original) == "retired"
        assert await env.run(runtime.narrate, original) == "retired"
        assert await env.run(runtime.settle, original, "execution_failed") == "retired"
        assert await env.run(runtime.prepare, new) == "ready"
        assert await env.run(runtime.decide, new) == "committed"
        assert adapter.invocations == 1
    finally:
        await pg.dispose()


async def test_tool_business_key_scope_and_parameter_conflict(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    try:
        ref = await _admit(factory)
        owner = UUID(ref.tenant_id)
        async with factory.begin() as db:
            await admit(db, owner, "another", {"threadId": "another", "runId": "b",
                        "messages": [{"id": "m", "role": "user", "content": "b"}]}, [], "other", register_thread=True)
            # The second product is an isolated Tool OS fixture, with no client/API plugin.
            await db.execute(text("""
                UPDATE agent_threads SET product_code='fixture-product' WHERE tenant_id=:owner AND thread_id='another'
            """), {"owner": owner})
            runs = (await db.execute(text("""
                SELECT r.*,t.product_code FROM agent_runs r JOIN agent_threads t USING(tenant_id,thread_id)
                WHERE r.tenant_id=:owner ORDER BY r.run_id
            """), {"owner": owner})).mappings().all()
            same_key = {"key": "order-12", "args_hash": digest({"item": "x"})}
            original = await reserve_tool_execution(db, runs[0], ASK_TOOL, call_id="first", **same_key)
            other = await reserve_tool_execution(db, runs[1], ASK_TOOL, call_id="first", **same_key)
            second_tool = await reserve_tool_execution(db, runs[0], {**ASK_TOOL, "name": "another.tool"},
                                                       call_id="second", **same_key)
            assert len({r["tool_execution_id"] for r in (original, other, second_tool)}) == 3
            await db.execute(text("""
                UPDATE agent_tool_executions SET status='completed',result_ref='verified-result'
                WHERE tenant_id=:owner AND tool_execution_id=:id
            """), {"owner": owner, "id": original["tool_execution_id"]})
            replay = await reserve_tool_execution(db, runs[0], ASK_TOOL, call_id="first", **same_key)
            assert replay["result_ref"] == "verified-result" and replay["status"] == "completed"
            with pytest.raises(DomainRejected, match="idempotency_conflict"):
                await reserve_tool_execution(db, runs[0], ASK_TOOL, call_id="third", key="order-12",
                                             args_hash=digest({"item": "different"}))
    finally:
        await pg.dispose()


@pytest.mark.parametrize("mode", ["legacy", "unknown_version", "tampered"])
async def test_decision_checkpoint_recovery(postgres_url: str, mode: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    runtime = RuntimeActivities(factory, CountingPlugin())
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        async with runtime.transaction(ref) as session:
            row = (await session.execute(text("""
                SELECT checkpoint_id,state FROM agent_checkpoints
                WHERE tenant_id=:tenant AND run_id=:run AND state->>'next'='narrate'
            """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).mappings().one()
            state = dict(row["state"])
            assert state.pop("domain_commit_status") == "confirmed"
            state.pop("narrative")
            await session.execute(text("""
                UPDATE agent_checkpoints SET schema_version=:version,state=CAST(:state AS jsonb),state_sha256=:hash
                WHERE tenant_id=:tenant AND checkpoint_id=:id
            """), {"tenant": UUID(ref.tenant_id), "id": row["checkpoint_id"], "state": encoded(state),
                   "version": "future/99" if mode == "unknown_version" else "durable.ask/1",
                   "hash": bytes(32) if mode == "tampered" else digest(state)})
        expected = {"legacy": "committed", "unknown_version": "unsupported_checkpoint",
                    "tampered": "checkpoint_corrupt"}
        assert await env.run(runtime.narrate, ref) == expected[mode]
        if mode != "legacy":
            assert await env.run(runtime.settle, ref, expected[mode]) == "failed"
            async with runtime.transaction(ref) as session:
                node = await read_ask_node(session, ref)
                assert node and node.status == "completed"
                outcomes = (await session.execute(text("""
                    SELECT event_type FROM agent_event_log WHERE tenant_id=:tenant AND run_id=:run
                    AND event_type IN ('SUBAGENT_ERROR','SUBAGENT_FINISHED','RUN_ERROR') ORDER BY seq_id
                """), {"tenant": UUID(ref.tenant_id), "run": ref.run_id})).scalars().all()
                assert list(outcomes) == ["SUBAGENT_FINISHED", "RUN_ERROR"]
    finally:
        await pg.dispose()


async def test_cancel_at_provider_boundary_rolls_back_uncommitted_decision(postgres_url: str):
    entered, release = asyncio.Event(), asyncio.Event()

    class PausingPlugin(CountingPlugin):
        async def decide(self, *args):
            entered.set()
            await release.wait()
            return await super().decide(*args)

    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    adapter = PausingPlugin()
    runtime = RuntimeActivities(factory, adapter)
    env = ActivityEnvironment()
    task = None
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        task = asyncio.create_task(env.run(runtime.decide, ref))
        async with asyncio.timeout(10):
            await entered.wait()
            async with runtime.transaction(ref) as session:
                await cancel(session, UUID(ref.tenant_id), ref.run_id)
            release.set()
            assert await task == "effect_unknown"
        assert await env.run(runtime.settle, ref, "effect_unknown") == "cancelled"
        async with runtime.transaction(ref) as session:
            args = {"tenant": UUID(ref.tenant_id), "run": ref.run_id}
            assert await session.scalar(text("""
                SELECT status FROM agent_tool_executions WHERE tenant_id=:tenant AND run_id=:run
            """), args) == "manual_review"
            assert await session.scalar(text("""
                SELECT count(*) FROM agent_domain_commits WHERE tenant_id=:tenant AND run_id=:run
            """), args) == 0
            node = await read_ask_node(session, ref)
            assert node and node.status == "cancelled"
            assert await session.scalar(text("""
                SELECT payload #>> '{outcome,type}' FROM agent_event_log
                WHERE tenant_id=:tenant AND run_id=:run AND event_type='RUN_FINISHED'
            """), args) == "cancelled"
        assert adapter.invocations == 1
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await pg.dispose()


async def test_ask_domain_commit_and_cross_device_revision_resume(postgres_url: str, monkeypatch):
    class RecordedProvider:
        calls = 0

        async def ask(self, system_prompt, question, *, json_mode=False):
            self.calls += 1
            return LlmAnswer("先看看今天想穿的衣物。", 13)

    recorded = RecordedProvider()
    settings = get_settings()
    monkeypatch.setattr(settings, "ENABLE_ASK_AIDROBE", True)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "ENABLE_ASK_STRUCTURED_OUTPUT", False)
    monkeypatch.setattr(settings, "ENABLE_ASK_TOOLS", False)
    monkeypatch.setattr("app.infrastructure.durable.runtime_activities.llm_service", lambda: recorded)
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    runtime = RuntimeActivities(factory)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        await env.run(runtime.prepare, ref)
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.narrate, ref) == "committed"
        await env.run(runtime.settle, ref, "committed")
        owner = UUID(ref.tenant_id)
        async with runtime.transaction(ref) as session:
            owner_args = {"owner": owner}
            assert await session.scalar(text("""
                SELECT count(*) FROM ask_sessions WHERE user_id=:owner
            """), owner_args) == 1
            conversation = str(await session.scalar(text("""
                SELECT conversation_id FROM agent_thread_domains WHERE tenant_id=:owner AND thread_id='thread'
            """), owner_args))
            run_input = {"threadId": ref.thread_id, "runId": "edit",
                         "messages": [{"id": "edit-1", "role": "user", "content": "Use my current design."}]}
            await admit(session, owner, ref.thread_id, run_input, [{
                "aggregate_type": "ask_conversation", "aggregate_id": conversation, "expected_revision": 99,
            }], "design")
            edit = await _run_ref(session, owner, ref.thread_id, "edit")
        await env.run(runtime.prepare, edit)
        assert await env.run(runtime.decide, edit) == "interrupted"
        async with runtime.transaction(ref) as session:
            interrupt = await session.scalar(text("""
                SELECT interrupt_id FROM agent_interrupts WHERE tenant_id=:owner AND run_id='edit'
            """), owner_args)

        async def resume(run):
            try:
                async with runtime.transaction(ref) as session:
                    await admit(session, owner, ref.thread_id, {
                        "threadId": ref.thread_id, "runId": run, "messages": run_input["messages"],
                        "resume": [{"interruptId": interrupt, "status": "resolved",
                                    "payload": {"decision": "keep_current"}}],
                    }, [], run)
                return run
            except Refusal as exc:
                assert exc.status == 409
                return None

        attempts = await asyncio.gather(resume("phone"), resume("web"))
        assert len([run for run in attempts if run is not None]) == 1
        winner = next(run for run in attempts if run)
        async with runtime.transaction(ref) as session:
            followup = await _run_ref(session, owner, ref.thread_id, winner)
        assert await env.run(runtime.prepare, followup) == "receipt"
        assert await env.run(runtime.settle, followup, "receipt") == "completed"
        assert recorded.calls == 1
    finally:
        await pg.dispose()


@pytest.mark.parametrize("revoke", [True, False])
async def test_interrupted_document_cannot_resume_after_revocation_or_reset(postgres_url, monkeypatch, revoke):
    class RecordedProvider:
        calls = 0

        async def ask(self, system_prompt, question, *, json_mode=False):
            self.calls += 1
            return LlmAnswer("Checked wardrobe.", 13)

    recorded = RecordedProvider()
    settings = get_settings()
    for name, value in {
        "ENABLE_ASK_AIDROBE": True, "LLM_PROVIDER": "openai",
        "ENABLE_ASK_STRUCTURED_OUTPUT": False, "ENABLE_ASK_TOOLS": False,
        "ENABLE_DURABLE_ASK_TEXT_MATERIALS": True, "ENABLE_DURABLE_ASK_MATERIAL_SCOPE": True,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("app.infrastructure.durable.runtime_activities.llm_service", lambda: recorded)
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    runtime = RuntimeActivities(factory)
    env = ActivityEnvironment()
    try:
        ref = await _admit(factory)
        assert await env.run(runtime.prepare, ref) == "ready"
        assert await env.run(runtime.decide, ref) == "committed"
        assert await env.run(runtime.narrate, ref) == "committed"
        await env.run(runtime.settle, ref, "committed")
        owner = UUID(ref.tenant_id)
        async with runtime.transaction(ref) as db:
            conv = str(await db.scalar(text("""
                SELECT conversation_id FROM agent_thread_domains WHERE tenant_id=:owner AND thread_id=:thread
            """), {"owner": owner, "thread": ref.thread_id}))
            await admit(db, owner, ref.thread_id, {
                "threadId": ref.thread_id, "runId": "doc-conflict",
                "messages": [{"id": "doc", "role": "user", "content": [
                    {"type": "text", "text": "Use this document."},
                    {"type": "document", "source": {"type": "data", "mimeType": "text/plain",
                                                   "value": "cHJpdmF0ZSByZWZlcmVuY2U="}},
                ]}],
            }, [{"aggregate_type": "ask_conversation", "aggregate_id": conv, "expected_revision": 99}],
                "doc-conflict")
            edit = await _run_ref(db, owner, ref.thread_id, "doc-conflict")
        assert await env.run(runtime.prepare, edit) == "ready"
        assert await env.run(runtime.decide, edit) == "interrupted"
        async with runtime.transaction(ref) as db:
            await thread_record(db, owner, ref.thread_id, lock=True)
            interrupt = await db.scalar(text("""
                SELECT interrupt_id FROM agent_interrupts WHERE tenant_id=:owner AND run_id='doc-conflict'
            """), {"owner": owner})
            if revoke:
                receipt = await revoke_material_input(db, owner, ref.thread_id, "doc-conflict")
                assert receipt["revoked"]
            else:
                await db.execute(text("UPDATE users SET memory_context_reset_at=now() WHERE id=:owner"),
                                 {"owner": owner})
        async with runtime.transaction(ref) as db:
            await admit(db, owner, ref.thread_id, {
                "threadId": ref.thread_id, "runId": "doc-resume", "messages": [],
                "resume": [{"interruptId": interrupt, "status": "resolved",
                            "payload": {"decision": "retry_current"}}],
            }, [], "doc-resume")
            followup = await _run_ref(db, owner, ref.thread_id, "doc-resume")
        assert await env.run(runtime.prepare, followup) == "material_scope_unavailable"
        assert recorded.calls == 1
        async with runtime.transaction(ref) as db:
            assert await db.scalar(text("""
                SELECT count(*) FROM agent_provider_requests
                WHERE tenant_id=:owner AND run_id='doc-resume'
            """), {"owner": owner}) == 0
    finally:
        await pg.dispose()


async def test_thread_inspector_keeps_payloads_private_and_checks_reads(postgres_url: str):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    try:
        ref = await _admit(factory)
        owner = UUID(ref.tenant_id)
        async with factory.begin() as session:
            await append(session, owner, ref.thread_id, PendingEvent(ref.run_id, {
                "type": "TEXT_MESSAGE_START", "messageId": "private-sentinel-543", "role": "assistant",
            }))
            run = await runtime_activities._run(session, ref)
            effect = await reserve_tool_execution(
                session, run, ASK_TOOL, call_id="inspect", key="inspect-key",
                args_hash=digest({"question": "What can I wear?"}),
            )
            await session.execute(text("""
                UPDATE agent_tool_executions SET status='in_flight',attempt=1,
                    reconciliation_status='delivery_unknown',last_error='delivery_unknown'
                WHERE tenant_id=:owner AND tool_execution_id=:execution
            """), {"owner": owner, "execution": effect["tool_execution_id"]})
            await set_tenant(session, owner)
            await session.execute(text("""
                INSERT INTO agent_provider_requests (
                    tenant_id,request_attempt_id,run_id,tool_execution_id,provider,model,response_model,
                    operation,status,client_request_id,provider_request_id,response_id,stored,http_status,tokens_used
                ) VALUES (
                    :tenant,:attempt,:run,:execution,'openai','gpt-5.2','gpt-5.2-2026-12-01',
                    'ask','response_received','cli-inspector-123','req-inspector-123',
                    'resp-inspector-123',true,200,42
                )
            """), {
                "tenant": owner, "attempt": uuid4(), "run": ref.run_id,
                "execution": effect["tool_execution_id"],
            })
        report = await inspect(factory, owner, ref.thread_id, 1, 1, True)
        assert report["events"][0]["verified"] is True
        assert report["tools"][0]["status"] == "in_flight"
        assert report["tools"][0]["reconciliation"] == "delivery_unknown"
        assert len(report["provider_requests"]) == 1
        provider_request = report["provider_requests"][0]
        assert provider_request["provider"] == "openai"
        assert provider_request["model"] == "gpt-5.2"
        assert provider_request["response_model"] == "gpt-5.2-2026-12-01"
        assert provider_request["status"] == "response_received"
        assert provider_request["tokens_used"] == 42
        assert provider_request["provider_request_id"] == "req-inspector-123"
        assert provider_request["response_id"] == "resp-inspector-123"
        assert "private-sentinel-543" not in json.dumps(report)
        assert report["events"][0]["run"] != ref.run_id
        assert report["runs"][0]["recorded_cost_microunits"] is None
        async with factory.begin() as session:
            await session.execute(text("""
                UPDATE agent_event_log SET payload_sha256=decode(repeat('00',32),'hex')
                WHERE tenant_id=:owner AND thread_id=:thread AND seq_id=2
            """), {"owner": owner, "thread": ref.thread_id})
        with pytest.raises(InspectionError, match="ledger_checksum_mismatch"):
            await inspect(factory, owner, ref.thread_id, 1, 1, True)
    finally:
        await pg.dispose()
