import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.durable.plugin import DomainRejected, digest
from app.application.durable.runtime import RunRef
from app.application.durable.tool_catalog import ToolCatalog
from app.application.durable.tools import ASK_TOOL
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.tool_gateway import ProviderEvidence, ToolBinding, ToolGateway
from app.infrastructure.persistence.models.user import User


class ReservationProvider:
    supports_idempotency = True

    def __init__(self):
        self.state = ProviderEvidence("absent")
        self.sent = []
        self.cancelled = 0
        self.queries = 0

    async def apply(self, effect, arguments):
        self.sent.append(effect.execution_id)
        raise TimeoutError("ack lost")

    async def query(self, effect):
        self.queries += 1
        return self.state

    async def compensate(self, effect):
        self.cancelled += 1
        self.state = ProviderEvidence("compensated")
        raise TimeoutError("ack lost")


@pytest.fixture
async def setup_gateway(postgres_url):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    owner = uuid4()
    manifest = {
        **ASK_TOOL, "name": "fixture.reserve", "permission_scopes": ["reserve:write"],
        "side_effect_class": "write_reversible",
        "retry_policy": {"max_attempts": 2, "strategy": "reconcile_unknown"},
    }
    provider = ReservationProvider()
    grants = set()
    gateway = ToolGateway(factory, ToolCatalog("aidrobe", [manifest]), {
        manifest["name"]: ToolBinding(provider, provider.compensate),
    }, lambda row: frozenset(grants) if row["owner_id"] == owner else frozenset())
    try:
        async with factory.begin() as db:
            db.add(User(id=owner))
            await db.flush()
            await admit(db, owner, "thread", {"threadId": "thread", "runId": "run",
                        "messages": [{"id": "user", "role": "user", "content": "request"}]}, [], "key",
                        register_thread=True)
            wid = await db.scalar(text("""
                UPDATE agent_runs SET status='running' WHERE tenant_id=:owner AND run_id='run' RETURNING workflow_id
            """), {"owner": owner})
        ref = RunRef(str(owner), "thread", "run", wid, 0)

        async def invoke(question="approved", *, undo=False):
            return await gateway.invoke(ref, manifest["name"], {"question": question},
                                        call_id="call", key="business-key", undo=undo)

        yield invoke, provider, grants, factory, owner, gateway, ref
    finally:
        await pg.dispose()


async def test_permission_query_before_retry_receipt_and_compensation(setup_gateway):
    invoke, provider, grants, factory, owner, gateway, ref = setup_gateway
    with pytest.raises(DomainRejected, match="tool_permission_denied"):
        await invoke()
    grants.add("reserve:write")
    assert await gateway.receipt(ref, "fixture.reserve", "business-key") is None
    with pytest.raises(DomainRejected, match="tool_input_invalid"):
        await invoke("")
    with pytest.raises(DomainRejected, match="effect_not_confirmed"):
        await invoke(undo=True)
    async with factory.begin() as db:
        count = await db.scalar(text("SELECT count(*) FROM agent_tool_executions WHERE tenant_id=:id"), {"id": owner})
        assert count == 0
    assert await invoke() == "reserved"  # Only after query, same key safe and one attempt remains.
    assert provider.queries == 1
    receipt = uuid4()
    output = {"answer_id": str(receipt), "item_ids": []}
    provider.state = ProviderEvidence("applied", receipt, output)
    assert await invoke() == await invoke() == "completed"
    confirmed = await gateway.receipt(ref, "fixture.reserve", "business-key")
    assert confirmed.result_ref == receipt and confirmed.result_sha256 == digest(output)
    assert len(provider.sent) == 2 and len(set(provider.sent)) == 1
    with pytest.raises(DomainRejected, match="idempotency_conflict"):
        await invoke("changed")
    grants.clear()
    with pytest.raises(DomainRejected, match="tool_permission_denied"):
        await gateway.receipt(ref, "fixture.reserve", "business-key")
    with pytest.raises(DomainRejected, match="tool_permission_denied"):
        await invoke(undo=True)
    grants.add("reserve:write")
    assert await invoke(undo=True) == await invoke(undo=True) == "compensated"
    assert provider.cancelled == 1
    async with factory.begin() as db:
        row = (await db.execute(text("""
            SELECT run_id,tool_call_id,idempotency_key,provider_request_id,attempt,result_ref,
                   result_sha256,reconciliation_status FROM agent_tool_executions WHERE tenant_id=:owner
        """), {"owner": owner})).one()
        assert tuple(row) == ("run", "call", "business-key", str(provider.sent[0]), 2, str(receipt),
                              digest(output), "compensated")


async def test_unqueryable_or_non_idempotent_call_stays_under_review(setup_gateway):
    invoke, provider, grants, *_ = setup_gateway
    grants.add("reserve:write")
    provider.supports_idempotency = False
    assert await invoke() == "manual_review"
    provider.state = ProviderEvidence("unknown")
    assert await invoke() == "manual_review"
    assert len(provider.sent) == 1
    provider.state = ProviderEvidence("applied", uuid4(), {"bad": "result"})
    assert await invoke() == "manual_review"
    with pytest.raises(DomainRejected, match="effect_not_confirmed"):
        await invoke(undo=True)
    assert provider.cancelled == 0


async def test_empty_lookup_cannot_overtake_live_dispatch(setup_gateway):
    invoke, provider, grants, *_ = setup_gateway
    grants.add("reserve:write")
    entered, finish = asyncio.Event(), asyncio.Event()
    receipt = uuid4()

    async def slow_apply(effect, arguments):
        provider.sent.append(effect.execution_id)
        entered.set()
        await finish.wait()
        return ProviderEvidence("applied", receipt, {"answer_id": str(receipt), "item_ids": []})

    provider.apply = slow_apply
    async with asyncio.timeout(5):
        original = asyncio.create_task(invoke())
        try:
            await entered.wait()
            assert await invoke() == "in_flight"
        finally:
            finish.set()
            result = await original
        assert result == await invoke() == "completed"
        assert len(provider.sent) == 1


async def test_cross_run_replay_binds_call_id_and_exposes_the_original_receipt(setup_gateway):
    invoke, provider, grants, factory, owner, gateway, ref = setup_gateway
    grants.add("reserve:write")
    result_id = uuid4()
    provider.state = ProviderEvidence("applied", result_id, {"answer_id": str(result_id), "item_ids": []})
    assert await invoke() == "completed"
    async with factory.begin() as db:
        await admit(db, owner, "other", {"threadId": "other", "runId": "again",
                    "messages": [{"id": "m", "role": "user", "content": "retry"}]}, [], "again", register_thread=True)
        workflow = await db.scalar(text("""
            UPDATE agent_runs SET status='running' WHERE tenant_id=:owner AND run_id='again' RETURNING workflow_id
        """), {"owner": owner})
    replay = RunRef(str(owner), "other", "again", workflow, 0)
    name, args = "fixture.reserve", {"question": "approved"}
    assert await gateway.receipt(replay, name, "business-key") is None
    for target in (ref, replay):
        assert await gateway.invoke(target, name, args, call_id="new-call", key="business-key") == "completed"
        row = await gateway.receipt(target, name, "business-key")
        assert row.execution_id == provider.sent[0] and row.result_ref == result_id
        with pytest.raises(DomainRejected, match="idempotency_conflict"):
            await gateway.invoke(target, name, args, call_id="new-call", key="other-key")
    with pytest.raises(DomainRejected, match="tool_permission_denied"):
        await gateway.invoke(replay, name, args, call_id="new-call", key="business-key", undo=True)
    async with factory.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM agent_tool_calls WHERE tenant_id=:t"), {"t": owner}) == 3
        effects = await db.scalar(text("SELECT count(*) FROM agent_tool_executions WHERE tenant_id=:t"), {"t": owner})
        assert effects == 1 and len(provider.sent) == 1
        await db.execute(text("UPDATE agent_runs SET status='cancel_requested' WHERE tenant_id=:t AND run_id='again'"),
                         {"t": owner})
    with pytest.raises(DomainRejected, match="tool_permission_denied"):
        await gateway.invoke(replay, name, args, call_id="late-call", key="business-key")


async def test_receipt_reflects_durable_compensation_intent(setup_gateway):
    invoke, provider, grants, _, _, gateway, ref = setup_gateway
    grants.add("reserve:write")
    result_id = uuid4()
    provider.state = ProviderEvidence("applied", result_id, {"answer_id": str(result_id), "item_ids": []})
    assert await invoke() == "completed"
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_undo(effect):
        entered.set()
        await release.wait()
        return ProviderEvidence("compensated")

    gateway.bindings["fixture.reserve"] = ToolBinding(provider, delayed_undo)
    async with asyncio.timeout(5):
        task = asyncio.create_task(invoke(undo=True))
        try:
            await entered.wait()
            assert (await gateway.receipt(ref, "fixture.reserve", "business-key")).status == "in_flight"
        finally:
            release.set()
            assert await task == "compensated"
