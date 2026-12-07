"""Versioned graph validation and CI-only real Temporal/PostgreSQL recovery scenarios."""

import asyncio
import json
import os
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.worker import Replayer, Worker

from app.application.durable.dag import DagCall, DagDefinition, DagNode, NodeCall
from app.application.durable.runtime import RunRef
from app.infrastructure.durable.control import admit
from app.infrastructure.durable.dag_activities import DagActivities, DagRegistry
from app.infrastructure.durable.dag_workflow import RegisteredDagWorkflow
from app.infrastructure.durable.workflow import DecisionWorkflow
from app.infrastructure.persistence.models.user import User

FIXTURE = Path(__file__).resolve().parents[2] / "contracts/fixtures/dag/nested-read.json"
LIVE = pytest.mark.skipif(os.getenv("LIVE_DURABLE_RECOVERY") != "1", reason="requires dedicated CI services")


@workflow.defn(name="durable.aidrobe.decision.v1", sandboxed=False)
class PreviousDecision:
    @workflow.run
    async def run(self, ref: RunRef) -> str:
        return await workflow.execute_activity(
            "durable.decide.v1", ref, result_type=str, start_to_close_timeout=timedelta(minutes=4),
            heartbeat_timeout=timedelta(seconds=30), retry_policy=RetryPolicy(maximum_attempts=3),
        )


@LIVE
async def test_replay_decision_history_recorded_before_dag_patch():
    @activity.defn(name="durable.decide.v1")
    async def decided(ref: RunRef) -> str:
        return "committed"

    client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
    queue = "old-ask-" + uuid4().hex
    ref = RunRef(str(uuid4()), "t", "r", queue, 0)
    worker = Worker(client, task_queue=queue, workflows=[PreviousDecision], activities=[decided])
    async with worker, asyncio.timeout(30):
        handle = await client.start_workflow(PreviousDecision.run, ref, id=queue, task_queue=queue)
        assert await handle.result() == "committed"
    await Replayer(workflows=[DecisionWorkflow]).replay_workflow(await handle.fetch_history())


def definitions():
    spec = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [DagDefinition(spec["product"], graph["name"],
                          tuple(DagNode(**{**node, "needs": tuple(node.get("needs", ()))})
                                for node in graph["nodes"]), graph["output"])
            for graph in spec["definitions"]]


def test_registry_resolves_version_and_product_and_rejects_cycles():
    graphs = definitions()
    key = ("aidrobe", "fixture.read/1")
    readers = {key: object(), ("aidrobe", "fixture.join/1"): object()}
    registry = DagRegistry(graphs, readers)
    assert registry.definition("aidrobe", "fixture.context/1") == graphs[0]
    with pytest.raises(ApplicationError, match="unavailable"):
        registry.definition("other", "fixture.context/1")
    with pytest.raises(ValueError, match="duplicate"):
        DagRegistry([*graphs, graphs[0]], readers)
    with pytest.raises(ValueError, match="cyclic child"):
        DagRegistry([*graphs[:-1], replace(graphs[-1], nodes=(DagNode("item", graphs[0].name, "child"),))], readers)
    with pytest.raises(ValueError, match="cyclic DAG"):
        DagRegistry([replace(graphs[0], nodes=(DagNode("join", key[1], needs=("join",)),))], readers)
    with pytest.raises(ValueError, match="unregistered"):
        DagRegistry(graphs, {key: object()})
    # A deployment can compose more levels without adding scheduler code.
    nested = [graphs[-1]]
    for i in range(40):
        nested.append(DagDefinition("aidrobe", f"fixture.depth{i}/1",
                                    (DagNode("branch", nested[-1].name, "child"),), "branch"))
    DagRegistry(nested, readers)


async def running_ref(factory):
    owner = uuid4()
    async with factory.begin() as db:
        db.add(User(id=owner))
        await db.flush()
        await admit(db, owner, "tree", {"threadId": "tree", "runId": "r",
                    "messages": [{"id": "m", "role": "user", "content": "context"}]},
                    [], "dag", register_thread=True)
        workflow_id = await db.scalar(text("""
            UPDATE agent_runs SET status='running' WHERE tenant_id=:owner AND run_id='r' RETURNING workflow_id
        """), {"owner": owner})
    return RunRef(str(owner), "tree", "r", workflow_id, 0)


async def test_attempt_takeover_fences_stale_output_and_revalidates_checkpoint(postgres_url, monkeypatch):
    owner_ref = uuid4()
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    graph = definitions()[-1]
    activities = DagActivities(factory, DagRegistry([graph], {("aidrobe", "fixture.read/1"): object()}))
    try:
        run = await running_ref(factory)
        call = NodeCall(DagCall(run, graph.name), graph.nodes[0], {})
        attempt = SimpleNamespace(attempt=1)
        monkeypatch.setattr(activity, "info", lambda: attempt)
        _, old = await activities._claim(call, child=False)
        attempt.attempt = 2
        _, fresh = await activities._claim(call, child=False)
        assert fresh > old
        with pytest.raises(ApplicationError, match="fenced"):
            await activities._save(call, str(owner_ref), old)
        await activities._save(call, str(owner_ref), fresh)
        assert (await activities._claim(call, child=False))[0] == str(owner_ref)
        with pytest.raises(ApplicationError, match="identity_conflict"):
            await activities._claim(replace(call, inputs={"new": str(uuid4())}), child=False)
        async with factory.begin() as db:
            await db.execute(text("""
                UPDATE agent_checkpoints SET state='{}'::jsonb WHERE tenant_id=:tenant AND node_execution_id=:node
            """), {"tenant": UUID(run.tenant_id), "node": call.execution_id})
        with pytest.raises(ApplicationError, match="checkpoint_corrupt"):
            await activities._claim(call, child=False)
    finally:
        await engine.dispose()


@LIVE
@pytest.mark.parametrize("outcome", ["success", "error", "retry_exhausted", "cancel", "timeout"])
async def test_nested_temporal_joins_retries_checkpoints_and_closes_children(postgres_url, outcome):
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg, expire_on_commit=False)
    graphs = definitions()
    if outcome == "timeout":
        graphs[1] = replace(graphs[1], nodes=(replace(graphs[1].nodes[0], timeout_seconds=4),))
    calls = Counter()
    both = {name: asyncio.Event() for name in ("weather", "item")}
    active = asyncio.Event()
    received = {}

    async def read(db, call, principal):
        assert str(principal) == call.graph.run.tenant_id
        calls[call.node.key] += 1
        both[call.node.key].set()
        # Neither branch can finish until they have actually run in parallel.
        await asyncio.wait_for(both["weather" if call.node.key == "item" else "item"].wait(), 15)
        if call.node.key == "item":
            assert await db.scalar(text("SHOW transaction_read_only")) == "on"
            active.set()
            if outcome == "error":
                raise ApplicationError("fixture_failure", non_retryable=True)
            if outcome == "retry_exhausted":
                raise RuntimeError("retryable fixture read failed")
            if outcome in {"cancel", "timeout"}:
                await asyncio.Event().wait()
        return call.execution_id

    async def join(db, call, principal):
        calls["join"] += 1
        received.update(call.inputs)
        return call.execution_id

    activities = DagActivities(factory, DagRegistry(graphs, {("aidrobe", "fixture.read/1"): read,
                                                            ("aidrobe", "fixture.join/1"): join}))
    attempts = []

    @activity.defn(name="durable.dag.execute.v1")
    async def lose_ack(call: NodeCall) -> str:
        result = await activities.execute(call)
        if call.node.key == "item":
            attempts.append(activity.info().attempt)
            if len(attempts) == 1:
                raise RuntimeError("simulate lost Activity completion after checkpoint commit")
        return result

    client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
    queue = "dag-" + uuid4().hex
    try:
        ref = await running_ref(factory)
        graph = DagCall(ref, graphs[0].name)
        async with Worker(client, task_queue=queue, workflows=[RegisteredDagWorkflow],
                          activities=[activities.resolve, activities.open_child, activities.finish,
                                      activities.fail, lose_ack]), asyncio.timeout(80):
            handle = await client.start_workflow(RegisteredDagWorkflow.run, graph, id=ref.workflow_id, task_queue=queue)
            if outcome == "cancel":
                await active.wait()
                await handle.signal(RegisteredDagWorkflow.request_cancel)
            if outcome != "success":
                with pytest.raises(WorkflowFailureError):
                    await handle.result()
            else:
                assert await handle.result() == str(NodeCall(graph, graphs[0].nodes[-1], {}).execution_id)
                assert attempts == [1, 2] and calls == {"item": 1, "weather": 1, "join": 1}
        outer = str(NodeCall(graph, graphs[0].nodes[0], {}).execution_id)
        branch = DagCall(ref, graphs[1].name, outer)
        inner = str(NodeCall(branch, graphs[1].nodes[0], {}).execution_id)
        if outcome == "success":
            leaf = DagCall(ref, graphs[2].name, inner)
            assert received == {"closet": str(NodeCall(leaf, graphs[2].nodes[0], {}).execution_id),
                                "weather": str(NodeCall(graph, graphs[0].nodes[1], {}).execution_id)}
            replay = Replayer(workflows=[RegisteredDagWorkflow])
            for workflow_id in (ref.workflow_id, f"{ref.workflow_id}/dag/{outer}", f"{ref.workflow_id}/dag/{inner}"):
                await replay.replay_workflow(await client.get_workflow_handle(workflow_id).fetch_history())
        else:
            assert not calls["join"]
            if outcome == "error":
                assert calls["item"] == 1
            if outcome == "retry_exhausted":
                assert calls["item"] == graphs[2].nodes[0].activity_attempts
        async with factory() as db:
            events = list(await db.scalars(text("""
                SELECT payload FROM agent_event_log WHERE tenant_id=:owner AND event_type LIKE 'SUBAGENT_%'
                ORDER BY seq_id
            """), {"owner": UUID(ref.tenant_id)}))
            expected = json.loads(FIXTURE.read_text(encoding="utf-8"))["expected_subagent_events"]
            by_id = {outer: "closet", inner: "inner"}
            if outcome != "success":
                expected = [[kind.replace("FINISHED", "ERROR"), key] for kind, key in expected]
            assert [[event["type"], by_id[event["subagentRunId"]]] for event in events] == expected
            assert events[1]["parentSubagentRunId"] == outer
    finally:
        await pg.dispose()
