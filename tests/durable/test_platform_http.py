import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.ask.task_plan import DesignerTaskPlan
from app.application.durable.control import CONTRACTS, Refusal, path_id
from app.application.durable.runtime import RunRef
from app.application.users.durable_data import erase_durable_data
from app.config.settings import get_settings
from app.infrastructure.durable.domain_inbox import ingest_receipt
from app.infrastructure.durable.domain_sync import advance_sync_run, ensure_sync_run
from app.infrastructure.durable.ledger import (
    PendingEvent,
    ThreadUnavailable,
    append,
    canonical_bytes,
    set_tenant,
)
from app.infrastructure.durable.observations import ObservationActivities
from app.infrastructure.durable.region import transfer_quiescent_thread
from app.infrastructure.durable.run_reconciliation import Execution, reconcile
from app.infrastructure.persistence.repositories.user_repo import SqlAlchemyUserRepository
from app.infrastructure.security.jwt.tokens import JwtTokenService
from app.main import create_app
from app.presentation.api import durable


def test_all_operations_have_executable_contract_examples() -> None:
    contract = CONTRACTS / "durable-profile/api.openapi.yaml"
    spec = json.loads(contract.read_bytes())
    registry: Registry = Registry()
    for file in [CONTRACTS / "ag-ui/1.0/schema.json", *CONTRACTS.glob("projections/*.json"),
                 *CONTRACTS.glob("durable-profile/*.schema.json")]:
        registry = registry.with_resource(file.as_uri(), Resource.from_contents(json.loads(file.read_bytes())))
    registry = registry.with_resource(contract.as_uri(), Resource.from_contents({
        "$schema": "https://json-schema.org/draft/2020-12/schema", **spec,
    }))
    ops = {op["operationId"]: (path, verb, op) for path, methods in spec["paths"].items()
           for verb, op in methods.items()}
    generation_ops = {name for name, (_, _, op) in ops.items()
                      if any(p.get("name") == "X-Durable-Thread-Generation" for p in op.get("parameters", []))}
    assert generation_ops == {"acceptRun", "cancelRun", "subscribeThread", "replayThread"}
    examples = json.loads((CONTRACTS / "fixtures/http/exchanges.json").read_bytes())
    assert set(ops) == {e["operationId"] for e in examples}
    app = create_app()
    registered = {route.path for route in app.routes if hasattr(route, "path")}
    # Faster/later FastAPI versions can use lazy included routers.
    registered |= {route.path for route in durable.router.routes if hasattr(route, "path")}
    assert set(spec["paths"]) <= registered
    for example in examples:
        request, response = example["request"], example["response"]
        path, method, op = ops[example["operationId"]]
        if "X-Durable-Thread-Generation" in request.get("headers", {}):
            assert example["operationId"] in generation_ops
        assert request["method"].lower() == method
        where = path.replace("~", "~0").replace("/", "~1")
        root = f"{contract.as_uri()}#/paths/{where}/{method}"
        if "json" in request:
            Draft202012Validator({"$ref": root + "/requestBody/content/application~1json/schema"},
                                 registry=registry).validate(request["json"])
        if "json" in response:
            code = str(response["status"])
            code = code if code in op["responses"] else "default"
            Draft202012Validator({"$ref": root + f"/responses/{code}/content/application~1json/schema"},
                                 registry=registry).validate(response["json"])
        elif "stream_file" in response:
            assert (CONTRACTS / "fixtures/http" / response["stream_file"]).is_file()


@pytest.fixture
async def platform(postgres_url, monkeypatch):
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(durable, "AsyncSessionLocal", factory)
    monkeypatch.setattr(get_settings(), "ENABLE_ASK_AIDROBE", True)
    monkeypatch.setattr(get_settings(), "LLM_PROVIDER", "qwen")
    owner = uuid4()
    try:
        async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://example",
                               headers={"X-User-Id": str(owner)}) as client:
            yield client, owner, factory
    finally:
        await engine.dispose()


def request_for(thread: str, run: str) -> dict:
    return {"input": {"threadId": thread, "runId": run, "messages": [
        {"id": "m", "role": "user", "content": "推荐一套适合通勤的衣服。"}
    ]}}


async def test_admission_replay_and_owner_isolation(platform):
    client, owner, factory = platform
    thread = "opaque/衣橱"
    base = "/platform/v1/threads/" + path_id(thread)
    assert (await client.post("/platform/v1/threads", json={"thread_id": thread})).status_code == 201
    payload = request_for(thread, "r")
    headers = {"Idempotency-Key": "stable"}
    a, b = await asyncio.gather(*[client.post(base + "/runs", json=payload, headers=headers) for _ in range(2)])
    assert a.status_code == b.status_code == 202 and a.json() == b.json()
    assert a.json()["accepted_seq_id"] == "1"
    changed = await client.post(base + "/runs", json=request_for(thread, "other"), headers=headers)
    assert changed.status_code == 409 and changed.json()["code"] == "idempotency_conflict"
    assert (await client.get(base, headers={"X-User-Id": str(uuid4())})).status_code == 404
    assert (await client.get(base + "/events?after_seq=2")).status_code == 409
    replay = await client.post(base + "/replay", json={"after_seq": "0"})
    assert replay.json()["events"][0]["event"] == {
        "type": "RUN_STARTED", "runId": "r", "threadId": thread, "protocolVersion": "1.0",
    }
    assert (await client.post("/platform/v1/runs/r/cancel")).json()["status"] == "cancel_requested"
    async with factory.begin() as db:
        await set_tenant(db, owner)
        count = await db.scalar(text("SELECT count(*) FROM agent_command_outbox WHERE tenant_id=:o"), {"o": owner})
        assert count == 2
        await erase_durable_data(db, owner)
    assert (await client.get(base)).status_code == 404


async def test_production_runtime_opt_in_preserves_existing_admissions_and_reads(platform, monkeypatch):
    client, owner, factory = platform
    settings = get_settings()
    thread = "production-rollout"
    base = f"/platform/v1/threads/{thread}"
    caps = "/platform/v1/products/aidrobe/capabilities"
    assert (await client.post("/platform/v1/threads", json={"thread_id": thread})).status_code == 201
    tokens = JwtTokenService(settings)
    async with factory.begin() as db:
        session = await SqlAlchemyUserRepository(db).create_session(
            owner, tokens.hash_token(str(uuid4())), datetime.now(UTC) + timedelta(days=1),
        )
        access = tokens.create_access_token(owner, session.id)
    monkeypatch.setattr(settings, "APP_ENV", "prod")
    monkeypatch.setattr(settings, "LLM_ROUTING_MODE", "static")
    monkeypatch.setattr(settings, "QWEN_API_KEY", None)
    monkeypatch.setattr(settings, "ENABLE_DURABLE_RUNTIME", False)
    assert (await client.get(caps)).status_code == 401  # Development shortcut must not work.
    auth = {"Authorization": f"Bearer {access}"}
    assert (await client.get(caps, headers=auth)).json()["capabilities"] == []
    assert (await client.get("/platform/v1/tools", headers=auth)).json()["tools"] == []
    payload = request_for(thread, "first")
    headers = {**auth, "Idempotency-Key": "first"}
    denied = await client.post(base + "/runs", json=payload, headers=headers)
    assert denied.status_code == 503 and denied.json()["code"] == "adapter_disabled"
    observed = {"input": {"threadId": thread, "runId": "observe", "messages": []},
                "execution": {"observe": {"kind": "import", "resource_id": str(uuid4())}}}
    assert (await client.post(base + "/runs", json=observed,
                              headers={**auth, "Idempotency-Key": "observe"})).status_code == 503
    standard = await client.post("/agui/v1/agent", json=payload["input"], headers=auth)
    assert standard.status_code == 503
    async with factory.begin() as db:
        await set_tenant(db, owner)
        assert await db.scalar(text("SELECT count(*) FROM agent_runs WHERE tenant_id=:o"), {"o": owner}) == 0
        assert await db.scalar(text("SELECT count(*) FROM agent_command_outbox WHERE tenant_id=:o"),
                               {"o": owner}) == 0

    monkeypatch.setattr(settings, "ENABLE_DURABLE_RUNTIME", True)
    assert "aidrobe.ask" not in (await client.get(caps, headers=auth)).json()["capabilities"]
    assert (await client.post(base + "/runs", json=payload, headers=headers)).status_code == 503
    monkeypatch.setattr(settings, "QWEN_API_KEY", "test-provider-key")
    assert "aidrobe.ask" in (await client.get(caps, headers=auth)).json()["capabilities"]
    assert "observe.import" in (await client.get(caps, headers=auth)).json()["capabilities"]
    accepted = await client.post(base + "/runs", json=payload, headers=headers)
    assert accepted.status_code == 202

    monkeypatch.setattr(settings, "ENABLE_DURABLE_RUNTIME", False)
    assert (await client.get(caps, headers=auth)).json()["capabilities"] == []
    retry = await client.post(base + "/runs", json=payload, headers=headers)
    assert retry.status_code == 202 and retry.json() == accepted.json()
    assert (await client.post(base + "/runs", json=request_for(thread, "second"),
                              headers={**auth, "Idempotency-Key": "second"})).status_code == 503
    assert (await client.get("/platform/v1/runs/first", headers=auth)).status_code == 200
    assert (await client.get(base + "/snapshot", headers=auth)).status_code == 200
    assert (await client.post(base + "/replay", json={"after_seq": "0"}, headers=auth)).status_code == 200
    assert (await client.post("/platform/v1/runs/first/cancel", headers=auth)).status_code == 202
    async with factory.begin() as db:
        await set_tenant(db, owner)
        assert await db.scalar(text("SELECT count(*) FROM agent_runs WHERE tenant_id=:o"), {"o": owner}) == 1
        assert await db.scalar(text("SELECT count(*) FROM agent_command_outbox WHERE tenant_id=:o"),
                               {"o": owner}) == 2


async def test_material_history_and_revocation_are_owner_scoped_and_do_not_start_runs(platform, monkeypatch):
    client, owner, factory = platform
    settings = get_settings()
    monkeypatch.setattr(settings, "ENABLE_DURABLE_ASK_TEXT_MATERIALS", True)
    monkeypatch.setattr(settings, "ENABLE_DURABLE_ASK_MATERIAL_SCOPE", True)
    thread, conv = "material-life", uuid4()
    created = await client.post("/platform/v1/threads", json={"thread_id": thread})
    assert created.status_code == 201
    generation = created.json()["thread_generation"]
    base = f"/platform/v1/aidrobe/threads/{thread}/materials"
    assert (await client.get(base + "/history")).status_code == 404
    async with factory.begin() as db:
        await set_tenant(db, owner)
        await db.execute(text("INSERT INTO ask_conversations(id,user_id,message_count) VALUES (:conv,:owner,0)"),
                         {"conv": conv, "owner": owner})
        await db.execute(text("""
            INSERT INTO agent_thread_domains(tenant_id,thread_id,conversation_id)
            VALUES (:owner,:thread,:conv)
        """), {"owner": owner, "thread": thread, "conv": conv})
    content = [{"type": "text", "text": "Please consider the reference"},
               {"type": "document", "source": {"type": "data", "mimeType": "text/plain",
                                               "value": "UFJJVkFURV9MSUZFQ1lDTEU="}}]
    payload = {"input": {"threadId": thread, "runId": "original", "messages": [
        {"id": "q", "role": "user", "content": content},
    ]}, "execution": {"domain_preconditions": [
        {"aggregate_type": "ask_conversation", "aggregate_id": str(conv), "expected_revision": 0},
    ]}}
    assert (await client.post(f"/platform/v1/threads/{thread}/runs", json=payload,
                              headers={"Idempotency-Key": "source"})).status_code == 202
    history = await client.get(base + "/history")
    assert history.status_code == 200
    assert history.json()["sources"][0]["count"] == 1
    assert "UFJJVkFURV9MSUZFQ1lDTEU=" not in history.text and "PRIVATE_LIFECYCLE" not in history.text
    assert (await client.get(base + "/history", headers={"X-User-Id": str(uuid4())})).status_code == 404
    body = {"input_run_id": "original"}
    assert (await client.post(base + "/revoke", json=body)).status_code == 422
    headers = {"X-Durable-Thread-Generation": generation}
    busy = await client.post(base + "/revoke", json=body, headers=headers)
    assert busy.status_code == 409 and busy.json()["code"] == "material_scope_busy"
    async with factory.begin() as db:
        await set_tenant(db, owner)
        await db.execute(text("""
            UPDATE agent_runs SET status='completed' WHERE tenant_id=:owner AND run_id='original'
        """), {"owner": owner})
        await db.execute(text("""
            UPDATE agent_thread_domains SET material_source_run_id='original',material_input_run_id='original'
            WHERE tenant_id=:owner AND thread_id=:thread
        """), {"owner": owner, "thread": thread})
    stale = await client.post(base + "/revoke", json=body,
                              headers={"X-Durable-Thread-Generation": str(uuid4())})
    assert stale.status_code == 410
    first = await client.post(base + "/revoke", json=body, headers=headers)
    assert first.status_code == 200 and first.json() == {
        "input_run_id": "original", "revoked": True, "source_run_id": None,
    }
    assert (await client.post(base + "/revoke", json=body, headers=headers)).json() == first.json()
    history = (await client.get(base + "/history")).json()
    assert history["sources"][0]["state"] == "revoked" and not history["sources"][0]["is_current"]
    async with factory.begin() as db:
        await set_tenant(db, owner)
        assert await db.scalar(text("SELECT count(*) FROM agent_runs WHERE tenant_id=:owner"), {"owner": owner}) == 1
        assert await db.scalar(text("""
            SELECT count(*) FROM agent_provider_requests WHERE tenant_id=:owner
        """), {"owner": owner}) == 0
        await db.execute(text("DELETE FROM ask_conversations WHERE id=:conv"), {"conv": conv})
    assert (await client.get(base + "/history")).status_code == 404
    async with factory.begin() as db:
        await set_tenant(db, owner)
        new_conv = uuid4()
        await db.execute(text("INSERT INTO ask_conversations(id,user_id,message_count) VALUES (:conv,:owner,0)"),
                         {"conv": new_conv, "owner": owner})
        await db.execute(text("""
            INSERT INTO agent_thread_domains(tenant_id,thread_id,conversation_id) VALUES (:owner,:thread,:conv)
        """), {"owner": owner, "thread": thread, "conv": new_conv})
    assert (await client.get(base + "/history")).json()["sources"] == []
    assert (await client.post(base + "/revoke", json=body, headers=headers)).status_code == 404


async def test_observation_never_repeats_import(platform):
    client, owner, factory = platform
    base = "/platform/v1/threads/watch"
    resource = uuid4()
    assert (await client.post("/platform/v1/threads", json={"thread_id": "watch"})).status_code == 201
    async with factory.begin() as db:
        await db.execute(text("""
            INSERT INTO import_tasks(id,user_id,input_type,source_type,task_status,input_payload)
            VALUES (:r,:o,'image','album','queued','{}')
        """), {"o": owner, "r": resource})
    payload = {"input": {"threadId": "watch", "runId": "w", "messages": []},
               "execution": {"observe": {"kind": "import", "resource_id": str(resource)}}}
    accepted = await client.post(base + "/runs", headers={"Idempotency-Key": "watch"}, json=payload)
    assert accepted.status_code == 202
    async with factory.begin() as db:
        for stage in ["processing", "waiting_confirm"]:
            await db.execute(text("UPDATE import_tasks SET task_status=:s WHERE id=:r AND user_id=:o"),
                             {"s": stage, "r": resource, "o": owner})
    activity = ObservationActivities(factory)
    async with factory.begin() as db:
        await set_tenant(db, owner)
        workflow_id = await db.scalar(text("""
            SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id='w'
        """), {"owner": owner})
    ref = RunRef(str(owner), "watch", "w", workflow_id, 0, "observe")
    assert await activity.deliver(ref) == "completed"
    assert await activity.deliver(ref) == "completed"
    events = (await client.post(base + "/replay", json={})).json()["events"]
    assert [e["event"]["content"]["stage"] for e in events if e["event"]["type"] == "ACTIVITY_SNAPSHOT"] == [
        "queued", "processing", "waiting_confirm"
    ]
    assert events[-1]["event"]["outcome"]["type"] == "success"


async def test_cross_database_receipt_states(platform):
    client, owner, factory = platform
    created = await client.post("/platform/v1/threads", json={"thread_id": "receipt"})
    generation = UUID(created.json()["thread_generation"])
    base = "/platform/v1/threads/receipt"
    await client.post(base + "/runs", json=request_for("receipt", "relay"), headers={"Idempotency-Key": "a"})
    commit = str(uuid4())

    async def ingest(status: str):
        state = {"com.example.durable": {"projection_version": 1, "domain_commit": {
                    "id": commit, "status": status, "domain_revisions": [
                        {"aggregate_type": "outfit", "aggregate_id": "outfit-A", "revision": 1}]}},
                 "aidrobe": {"item_ids": []}}
        async with factory.begin() as db:
            await ingest_receipt(db, owner, "receipt", "relay", 0, status, state, thread_generation=generation)

    await ingest("pending_sync")
    await ingest("reconciling")
    await ingest("failed")
    await ingest("failed")
    snap = (await client.get(base + "/snapshot")).json()
    assert snap["through_seq_id"] == "4"
    assert snap["state_projection"]["com.example.durable"]["domain_commit"]["status"] == "failed"


async def test_old_cursor_and_commands_cannot_attach_to_recreated_thread(platform):
    client, owner, factory = platform
    base = "/platform/v1/threads/reused"
    payload = request_for("reused", "same-run")
    workflows = []
    generations = []
    for attempt in range(2):
        thread = await client.post("/platform/v1/threads", json={"thread_id": "reused"})
        generations.append(thread.json()["thread_generation"])
        response = await client.post(base + "/runs", json=payload, headers={"Idempotency-Key": "send"})
        assert response.status_code == 202
        async with factory.begin() as db:
            await set_tenant(db, owner)
            workflows.append(await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND run_id='same-run'
            """), {"owner": owner}))
            if attempt == 0:
                await erase_durable_data(db, owner)
    assert len(set(workflows)) == len(set(generations)) == 2
    old = {"X-Durable-Thread-Generation": generations[0]}
    for response in [
        await client.get(base + "/events?after_seq=1", headers=old),
        await client.post(base + "/replay", json={"after_seq": "1"}, headers=old),
        await client.post(base + "/runs", json=payload, headers={**old, "Idempotency-Key": "send"}),
        await client.post("/platform/v1/runs/same-run/cancel", headers=old),
    ]:
        assert response.status_code == 410
        assert response.json()["data"]["snapshot_url"] == base + "/snapshot"
    assert (await client.get("/platform/v1/runs/same-run")).json()["status"] == "accepted"
    snap = (await client.get(base + "/snapshot")).json()
    assert snap["thread_generation"] == generations[1]


async def test_corrupt_ledger_page_cannot_be_replayed_or_installed_as_snapshot(platform):
    client, owner, factory = platform
    thread = "checksum"
    base = f"/platform/v1/threads/{thread}"
    await client.post("/platform/v1/threads", json={"thread_id": thread})
    result = await client.post(base + "/runs", headers={"Idempotency-Key": "check"}, json=request_for(thread, "r"))
    assert result.status_code == 202
    async with factory.begin() as db:
        await set_tenant(db, owner)
        await db.execute(text("""
            UPDATE agent_event_log SET payload_sha256=decode(repeat('00',32),'hex')
            WHERE tenant_id=:tenant AND thread_id=:thread AND seq_id=1
        """), {"tenant": owner, "thread": thread})
    for response in [await client.post(base + "/replay", json={}), await client.get(base + "/snapshot")]:
        assert response.status_code == 503
        assert response.json()["code"] == "ledger_unavailable"


async def test_quiescent_transfer_fences_generation_epoch_and_writer_region(platform, monkeypatch):
    client, owner, factory = platform
    thread = "handover"
    response = await client.post("/platform/v1/threads", json={"thread_id": thread})
    generation = UUID(response.json()["thread_generation"])

    async def transfer(source, target, epoch, generation):
        async with factory.begin() as db:
            return await transfer_quiescent_thread(db, owner, thread, source=source, target=target,
                                                   expected_epoch=epoch, expected_generation=generation)

    with pytest.raises(Refusal, match="incarnation"):
        await transfer("local", "west", 0, uuid4())
    assert await transfer("local", "west", 0, generation) == 1
    assert await transfer("local", "west", 0, generation) == 1
    url = f"/platform/v1/threads/{thread}/runs"
    body = request_for(thread, "run")
    headers = {"Idempotency-Key": "send"}
    assert (await client.post(url, json=body, headers=headers)).status_code == 421
    monkeypatch.setattr(get_settings(), "DURABLE_REGION", "west")
    assert (await client.post(url, json=body, headers=headers)).status_code == 202
    with pytest.raises(Refusal, match="Active workflows"):
        await transfer("west", "east", 1, generation)
    stage = PendingEvent("run", {"type": "STEP_STARTED", "stepName": "verify"})
    with pytest.raises(ThreadUnavailable):
        async with factory.begin() as db:
            await append(db, owner, thread, stage, expected_epoch=0)
    monkeypatch.setattr(get_settings(), "DURABLE_REGION", "local")
    with pytest.raises(ThreadUnavailable):
        async with factory.begin() as db:
            await append(db, owner, thread, stage, expected_epoch=1)
    assert (await client.get(f"/platform/v1/threads/{thread}")).json()["latest_seq_id"] == "1"


async def test_interrupt_bundle_rejects_stale_run_and_allows_expired_abandonment(platform):
    client, owner, factory = platform
    base = "/platform/v1/threads/interrupts"
    await client.post("/platform/v1/threads", json={"thread_id": "interrupts"})
    for run in ["older", "latest"]:
        accepted = await client.post(base + "/runs", json=request_for("interrupts", run),
                                     headers={"Idempotency-Key": run})
        assert accepted.status_code == 202
    # Both Runs were accepted before either encountered its revision conflict.
    for run in ["older", "latest"]:
        async with factory.begin() as db:
            await set_tenant(db, owner)
            await db.execute(text("""
                UPDATE agent_runs SET status='interrupted',end_seq_id=start_seq_id
                WHERE tenant_id=:owner AND run_id=:run
            """), {"owner": owner, "run": run})
            for suffix in ("live", "expired"):
                await db.execute(text("""
                    INSERT INTO agent_interrupts (tenant_id,thread_id,run_id,interrupt_id,user_id,reason,
                                                  response_schema,expires_at)
                    VALUES (:owner,'interrupts',:run,:id,:owner,'review','{"type":"boolean"}',
                            now() + CAST(:ttl AS interval))
                """), {"owner": owner, "run": run, "id": run + suffix,
                       "ttl": timedelta(days=1 if suffix == "live" else -1)})

    async def resume(run, entries):
        return await client.post(base + "/runs", headers={"Idempotency-Key": run}, json={
            "input": {"threadId": "interrupts", "runId": run, "messages": [], "resume": entries},
        })

    live = {"interruptId": "latestlive", "status": "resolved", "payload": True}
    expired = {"interruptId": "latestexpired", "status": "cancelled"}
    stale = [{**live, "interruptId": "olderlive"}, {**expired, "interruptId": "olderexpired"}]
    assert (await resume("stale", stale)).status_code == 409
    missing = await client.post(base + "/runs", json=request_for("interrupts", "omitted"),
                                headers={"Idempotency-Key": "omitted"})
    assert missing.status_code == 409 and missing.json()["code"] == "incomplete_resume"
    assert (await resume("partial", [live])).status_code == 409
    assert (await resume("expired", [live, {**expired, "status": "resolved", "payload": True}])).status_code == 409
    assert (await resume("valid", [live, expired])).status_code == 202
    assert (await client.get("/platform/v1/interrupts/latestexpired")).json()["status"] == "cancelled"
    assert (await client.get("/platform/v1/runs/partial")).status_code == 404


async def test_complete_frontend_receipts_are_consumed_together_and_history_is_reusable(platform):
    client, owner, factory = platform
    base = "/platform/v1/threads/tools"
    await client.post("/platform/v1/threads", json={"thread_id": "tools"})
    await client.post(base + "/runs", json=request_for("tools", "offer"), headers={"Idempotency-Key": "offer"})
    async with factory.begin() as db:
        await set_tenant(db, owner)
        await db.execute(text("""
            INSERT INTO agent_frontend_calls(tenant_id,thread_id,run_id,tool_call_id,tool_name)
            VALUES (:owner,'tools','offer',:call,'ui.focus_garment_slot')
        """), [{"owner": owner, "call": call} for call in ["first", "second"]])

    async def follow(run, messages):
        return await client.post(base + "/runs", headers={"Idempotency-Key": run}, json={
            "input": {"threadId": "tools", "runId": run, "messages": messages},
        })

    first = {"role": "tool", "id": "m1", "toolCallId": "first", "content": "", "error": "declined"}
    second = {"role": "tool", "id": "m2", "toolCallId": "second", "content": [
        {"type": "text", "text": '{"acknowledged":true}'},
    ]}
    assert (await follow("partial", [first])).status_code == 409
    assert (await follow("all", [first, second])).status_code == 202
    assert (await follow("again", [first, second])).status_code == 409
    user = {"role": "user", "id": "m3", "content": [{"type": "text", "text": "下一套"}]}
    assert (await follow("next", [first, second, user])).status_code == 202
    assert (await follow("altered", [{**first, "error": "changed"}, second, user])).status_code == 409


async def test_index_repair_requires_matching_workflow_result_and_ledger_terminal(platform):
    client, owner, factory = platform
    thread, run = "reconcile", "interrupted"
    await client.post("/platform/v1/threads", json={"thread_id": thread})
    await client.post(f"/platform/v1/threads/{thread}/runs", json=request_for(thread, run),
                      headers={"Idempotency-Key": run})
    args = {"tenant": owner, "thread": thread, "run": run}
    async with factory.begin() as db:
        await set_tenant(db, owner)
        await append(db, owner, thread, PendingEvent(run, {
            "type": "RUN_FINISHED", "threadId": thread, "runId": run, "outcome": {
                "type": "interrupt", "interrupts": [{"id": "review", "reason": "review"}],
            },
        }))
        workflow = await db.scalar(text("""
            SELECT workflow_id FROM agent_runs WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
        """), args)

    async def lookup(key):
        assert key == workflow
        return outcome

    outcome = Execution(str(uuid4()), "COMPLETED", "completed")
    assert (await reconcile(factory, lookup, owner, thread, run, apply=True)).action == "verify_execution_history"
    outcome = Execution(outcome.history_id, "COMPLETED", "interrupted")
    assert (await reconcile(factory, lookup, owner, thread, run)).action == "index_repair_available"
    view = (await client.get(f"/platform/v1/runs/{run}")).json()
    assert view["status"] == "accepted" and view["end_seq_id"] is None
    assert (await reconcile(factory, lookup, owner, thread, run, apply=True)).action == "index_repaired"
    assert (await reconcile(factory, lookup, owner, thread, run, apply=True)).action == "consistent"
    assert (await client.get(f"/platform/v1/runs/{run}")).json()["end_seq_id"] == "2"
    replay = (await client.post(f"/platform/v1/threads/{thread}/replay", json={})).json()
    assert len(replay["events"]) == 2


async def test_ledger_and_partition_reads_obey_tenant_scope_with_non_owner_role(platform):
    client, owner, factory = platform
    other = uuid4()
    for user in [owner, other]:
        headers = {"X-User-Id": str(user), "Idempotency-Key": "first"}
        assert (await client.post("/platform/v1/threads", json={"thread_id": "same"}, headers=headers)).is_success
        assert (await client.post("/platform/v1/threads/same/runs", headers=headers,
                                  json=request_for("same", "same"))).is_success

    # Exercise actual RLS inside the disposable GitHub testcontainer. Roles and
    # grants are rolled back with this transaction. No deployment role is used.
    async with factory() as db:
        async with db.begin():
            for user in [owner, other]:
                await set_tenant(db, user)
                await db.execute(text("""
                    INSERT INTO agent_provider_requests (
                        tenant_id,request_attempt_id,run_id,tool_execution_id,provider,model,operation,status
                    ) VALUES (:tenant,:attempt,'same',:execution,'openai','gpt-test','ask','dispatching')
                """), {"tenant": user, "attempt": uuid4(), "execution": uuid4()})
            partition = await db.scalar(text("""
                SELECT tableoid::regclass::text FROM agent_event_log WHERE tenant_id=:tenant AND thread_id='same'
            """), {"tenant": owner})
            assert partition in {f"agent_event_log_p{n:02}" for n in range(32)}
            await db.execute(text("CREATE ROLE durable_verification_reader NOLOGIN"))
            await db.execute(text(
                f"GRANT SELECT ON agent_event_log,{partition},agent_provider_requests TO durable_verification_reader",
            ))
            await db.execute(text("SET LOCAL ROLE durable_verification_reader"))
            for table in ("agent_event_log", partition):
                rows = text(f"SELECT tenant_id FROM {table} WHERE thread_id='same' AND run_id='same'")
                await db.execute(text("SELECT set_config('durable.tenant_id','',true)"))
                assert not list(await db.scalars(rows))
                for user in [owner, other]:
                    await set_tenant(db, user)
                    assert list(await db.scalars(rows)) == [user]
            provider_rows = text("SELECT tenant_id FROM agent_provider_requests WHERE run_id='same'")
            await db.execute(text("SELECT set_config('durable.tenant_id','',true)"))
            assert not list(await db.scalars(provider_rows))
            for user in [owner, other]:
                await set_tenant(db, user)
                assert list(await db.scalars(provider_rows)) == [user]
            await db.rollback()


@pytest.mark.parametrize(("decision", "terminal"), [("confirmed", "completed"), ("failed", "failed")])
async def test_service_sync_run_survives_cancel_and_lost_source_ack(platform, decision, terminal, monkeypatch):
    client, owner, factory = platform
    thread = "domain-relay"
    created = await client.post("/platform/v1/threads", json={"thread_id": thread})
    generation = UUID(created.json()["thread_generation"])
    commit = uuid4()

    async def deliver(status):
        state = {"aidrobe": {"item_ids": []}, "com.example.durable": {"projection_version": 1,
                 "domain_commit": {"id": str(commit), "status": status, "domain_revisions": []}}}
        async with factory.begin() as db:
            run = await ensure_sync_run(db, owner, thread, generation, 0, commit, receipt_id=status)
            await ingest_receipt(db, owner, thread, run, 0, status, state, thread_generation=generation)
            workflow = await db.scalar(text("""
                SELECT workflow_id FROM agent_runs WHERE tenant_id=:owner AND thread_id=:thread AND run_id=:run
            """), {"owner": owner, "thread": thread, "run": run})
        return RunRef(str(owner), thread, run, workflow, 0, "domain_sync")

    pending = await deliver("pending_sync")
    assert await advance_sync_run(factory, pending) == "running"
    await client.post(f"/platform/v1/runs/{pending.run_id}/cancel")
    assert (await deliver("pending_sync")).run_id == pending.run_id
    replacement = await deliver(decision)
    assert replacement.run_id != pending.run_id
    assert await advance_sync_run(factory, pending) == "cancelled"
    assert await advance_sync_run(factory, replacement) == terminal
    assert await advance_sync_run(factory, replacement) == terminal
    events = (await client.post(f"/platform/v1/threads/{thread}/replay", json={})).json()["events"]
    assert [e["event"]["type"] for e in events[:4]] == [
        "RUN_STARTED", "STATE_SNAPSHOT", "RUN_STARTED", "STATE_SNAPSHOT",
    ]
    assert events[4]["event"]["outcome"]["type"] == "cancelled"
    if terminal == "failed":
        assert events[5]["event"]["code"] == "domain_commit_failed"
    else:
        assert events[5]["event"]["outcome"]["type"] == "success"
    assert len(events) == 6
    async with factory.begin() as db:
        assert await transfer_quiescent_thread(db, owner, thread, source="local", target="west",
                                               expected_epoch=0, expected_generation=generation) == 1
    monkeypatch.setattr(get_settings(), "DURABLE_REGION", "west")
    # A receipt committed before transfer can still be acknowledged. A different
    # receipt carrying the old epoch cannot start a new delivery Run.
    await deliver(decision)
    with pytest.raises(Refusal, match="earlier lease epoch"):
        await deliver("reconciling")
    assert (await client.get(f"/platform/v1/threads/{thread}")).json()["latest_seq_id"] == "6"


async def test_if_match_is_bound_to_conversation_and_retries_use_original_precondition(platform):
    client, owner, factory = platform
    thread = "revision"
    path = f"/platform/v1/threads/{thread}/runs"
    assert (await client.post("/platform/v1/threads", json={"thread_id": thread})).status_code == 201
    payload = request_for(thread, "edit")
    headers = {"Idempotency-Key": "edit", "If-Match": '"3"'}
    conversation = uuid4()
    explicit = {"aggregate_type": "ask_conversation", "aggregate_id": str(conversation), "expected_revision": 3}

    missing = await client.post(path, headers=headers, json=payload)
    assert missing.status_code == 412 and missing.json()["code"] == "precondition_mismatch"
    async with factory.begin() as db:
        await set_tenant(db, owner)
        args = {"owner": owner, "conv": conversation, "thread": thread}
        await db.execute(text("""
            INSERT INTO ask_conversations(id,user_id,message_count,styling_revision) VALUES (:conv,:owner,0,3)
        """), args)
        await db.execute(text("""
            INSERT INTO agent_thread_domains(tenant_id,thread_id,conversation_id) VALUES (:owner,:thread,:conv)
        """), args)

    for tag in ['W/"3"', '"03"', '*', '3', '"3","4"', '"9007199254740992"']:
        reply = await client.post(path, headers={**headers, "If-Match": tag}, json=payload)
        assert reply.status_code == 412 and reply.json()["code"] == "precondition_mismatch"
    repeated = await client.post(path, headers=[*headers.items(), ("If-Match", '"3"')], json=payload)
    assert repeated.status_code == 412
    for wrong in [{"expected_revision": 2}, {"aggregate_id": str(uuid4())}]:
        response = await client.post(path, headers=headers, json={
            **payload, "execution": {"domain_preconditions": [{**explicit, **wrong}]},
        })
        assert response.status_code == 412
    observation = await client.post(path, headers=headers, json={
        "input": {**payload["input"], "messages": []},
        "execution": {"observe": {"kind": "import", "resource_id": str(uuid4())}},
    })
    assert observation.status_code == 422 and observation.json()["code"] == "invalid_observation"

    accepted = await client.post(path, headers=headers, json=payload)
    assert accepted.status_code == 202
    async with factory.begin() as db:
        await set_tenant(db, owner)
        assert await db.scalar(text("""
            SELECT domain_preconditions FROM agent_runs WHERE tenant_id=:owner AND thread_id=:thread AND run_id='edit'
        """), args) == [explicit]
        await db.execute(text("""
            UPDATE ask_conversations SET styling_revision=4 WHERE user_id=:owner AND id=:conv
        """), args)
    identified = {**payload, "execution": {"domain_preconditions": [explicit]}}
    for body, tags in [(payload, headers), (identified, headers), (identified, {"Idempotency-Key": "edit"})]:
        replay = await client.post(path, headers=tags, json=body)
        assert replay.status_code == 202 and replay.json() == accepted.json()
    changed = await client.post(path, headers={**headers, "If-Match": '"4"'}, json=payload)
    assert changed.status_code == 409 and changed.json()["code"] == "idempotency_conflict"
    fresh = request_for(thread, "next")
    stale = await client.post(path, headers={**headers, "Idempotency-Key": "next"}, json=fresh)
    assert stale.status_code == 412
    # A prior body-only admission and a later header-only retry are equivalent in both orders.
    tags = {"Idempotency-Key": "next"}
    named = await client.post(path, headers=tags, json={
        **fresh, "execution": {"domain_preconditions": [{**explicit, "expected_revision": 4.0}]},
    })
    retried = await client.post(path, headers={**tags, "If-Match": '"4"'}, json=fresh)
    assert named.status_code == retried.status_code == 202 and named.json() == retried.json()
    async with factory.begin() as db:
        await set_tenant(db, owner)
        assert await db.scalar(text("""
            SELECT count(*) FROM agent_command_outbox WHERE tenant_id=:owner AND thread_id=:thread
        """), args) == 2


async def test_designer_task_plan_rows_obey_tenant_scope_with_non_owner_role(platform):
    client, owner, factory = platform
    other = uuid4()
    thread = "designer-plan-rls"
    for user in [owner, other]:
        headers = {"X-User-Id": str(user), "Idempotency-Key": "designer-plan"}
        assert (await client.post(
            "/platform/v1/threads", json={"thread_id": thread}, headers=headers,
        )).is_success
        assert (await client.post(
            f"/platform/v1/threads/{thread}/runs",
            headers=headers,
            json=request_for(thread, "same-run"),
        )).is_success

    execution_id = uuid4()
    plan = DesignerTaskPlan(
        execution_id=str(execution_id),
        request_sha256="a" * 64,
        mode="local_adjustment",
        target_slots=[],
        source_item_ids=[],
        source_item_categories={},
        change_item_ids=[],
        preserved_item_ids=[],
        flexible_item_ids=[],
        required_target_slots=[],
        locked_item_ids=[],
        locked_item_categories={},
        excluded_item_ids=[],
        minimum_replacement_count=0,
        verification_required=True,
        budget=None,
    ).model_dump(mode="json")
    digest = hashlib.sha256(canonical_bytes(plan)).digest()
    role = "designer_plan_reader_" + uuid4().hex
    async with factory() as db:
        async with db.begin():
            for user in [owner, other]:
                await set_tenant(db, user)
                await db.execute(text("""
                    INSERT INTO agent_designer_task_plans (
                        tenant_id,run_id,tool_execution_id,design_plan,design_plan_sha256
                    ) VALUES (:tenant,:run,:execution,CAST(:plan AS jsonb),:digest)
                """), {
                    "tenant": user, "run": "same-run", "execution": execution_id,
                    "plan": canonical_bytes(plan).decode(), "digest": digest,
                })
            await db.execute(text(f"CREATE ROLE {role} NOLOGIN NOBYPASSRLS"))
            await db.execute(text(f"GRANT SELECT ON agent_designer_task_plans TO {role}"))
            await db.execute(text(f"SET LOCAL ROLE {role}"))
            query = text("""
                SELECT tenant_id FROM agent_designer_task_plans
                WHERE run_id='same-run' AND tool_execution_id=:execution
            """)
            await db.execute(text("SELECT set_config('durable.tenant_id','',true)"))
            assert not list(await db.scalars(query, {"execution": execution_id}))
            for user in [owner, other]:
                await set_tenant(db, user)
                assert list(await db.scalars(query, {"execution": execution_id})) == [user]
            await db.rollback()


async def test_designer_plan_update_is_rejected_by_database_trigger(platform):
    client, owner, factory = platform
    thread = "designer-plan-immutable"
    assert (await client.post(
        "/platform/v1/threads", json={"thread_id": thread},
    )).is_success
    assert (await client.post(
        f"/platform/v1/threads/{thread}/runs",
        headers={"Idempotency-Key": "designer-plan-immutable"},
        json=request_for(thread, "immutable-run"),
    )).is_success

    execution_id = uuid4()
    plan = DesignerTaskPlan(
        execution_id=str(execution_id),
        request_sha256="c" * 64,
        mode="local_adjustment",
        target_slots=[],
        source_item_ids=[],
        source_item_categories={},
        change_item_ids=[],
        preserved_item_ids=[],
        flexible_item_ids=[],
        required_target_slots=[],
        locked_item_ids=[],
        locked_item_categories={},
        excluded_item_ids=[],
        minimum_replacement_count=0,
        verification_required=True,
        budget=None,
    ).model_dump(mode="json")
    digest = hashlib.sha256(canonical_bytes(plan)).digest()
    async with factory.begin() as db:
        await set_tenant(db, owner)
        await db.execute(text("""
            INSERT INTO agent_designer_task_plans (
                tenant_id,run_id,tool_execution_id,design_plan,design_plan_sha256
            ) VALUES (:tenant,:run,:execution,CAST(:plan AS jsonb),:digest)
        """), {
            "tenant": owner, "run": "immutable-run", "execution": execution_id,
            "plan": canonical_bytes(plan).decode(), "digest": digest,
        })
        with pytest.raises(DBAPIError, match="Designer task plans are immutable"):
            async with db.begin_nested():
                await db.execute(text("""
                    UPDATE agent_designer_task_plans
                    SET design_plan_sha256=:digest
                    WHERE tenant_id=:tenant AND tool_execution_id=:execution
                """), {
                    "tenant": owner, "execution": execution_id, "digest": b"x" * 32,
                })
