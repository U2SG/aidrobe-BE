"""Worker-owned graph registry and fenced PostgreSQL checkpoints for read-only DAG nodes."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.application.durable.dag import AIDROBE_DECISION, DagCall, DagDefinition, NodeCall
from app.application.durable.plugin import digest, encoded
from app.application.durable.runtime import TERMINAL
from app.infrastructure.durable.ledger import set_tenant
from app.infrastructure.durable.runtime_activities import RunRetired, _emit, _heartbeats, _params, _run

# Handlers read principal-scoped product data and return opaque references. External effects use Tool OS.
ReadNode = Callable[[AsyncSession, NodeCall, UUID], Awaitable[UUID]]
_SCHEMA = "durable.dag-checkpoint/1"


def _reject(code: str) -> ApplicationError:
    return ApplicationError(code, non_retryable=True)


class DagRegistry:
    def __init__(
        self, definitions: Sequence[DagDefinition] = (AIDROBE_DECISION,),
        readers: Mapping[tuple[str, str], ReadNode] | None = None,
    ) -> None:
        self._definitions = {(d.product, d.name): d for d in definitions}
        self._readers = dict(readers or {})
        if len(self._definitions) != len(definitions):
            raise ValueError("duplicate versioned definition")
        children: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for d in definitions:
            key = (d.product, d.name)
            children[key] = set()
            for node in d.order():
                target = (d.product, node.target)
                if node.kind == "read" and target not in self._readers:
                    raise ValueError("unregistered read node")
                if node.kind == "child":
                    if target not in self._definitions or self._definitions[target] == AIDROBE_DECISION:
                        raise ValueError("unregistered or root-only child")
                    children[key].add(target)
                if node.kind == "aidrobe_decision" and d != AIDROBE_DECISION:
                    raise ValueError("legacy decision has its own effect and subagent boundary")
        resolved: set[tuple[str, str]] = set()
        while len(resolved) < len(children):
            ready = {key for key, dependencies in children.items() if dependencies <= resolved} - resolved
            if not ready:
                raise ValueError("cyclic child workflow definitions")
            resolved.update(ready)

    def definition(self, product: str, name: str) -> DagDefinition:
        definition = self._definitions.get((product, name))
        if definition is None:
            raise _reject("dag_definition_unavailable")
        return definition

    def reader(self, product: str, target: str) -> ReadNode:
        return self._readers[(product, target)]


class DagActivities:
    def __init__(self, factory: async_sessionmaker[AsyncSession], registry: DagRegistry | None = None) -> None:
        self.factory = factory
        self.registry = registry or DagRegistry()

    @asynccontextmanager
    async def _transaction(
        self, graph: DagCall, *, lock: bool = True, closing: bool = False, readonly: bool = False,
    ) -> AsyncIterator[tuple[AsyncSession, RowMapping]]:
        async with self.factory.begin() as db:
            if readonly:
                await db.execute(text("SET TRANSACTION READ ONLY"))
            await set_tenant(db, UUID(graph.run.tenant_id))
            try:
                run = await _run(db, graph.run, lock=lock)
            except RunRetired as exc:
                raise _reject("dag_run_retired") from exc
            active = run["status"] == "running" and not run["deactivated_at"] and not run["purged_at"]
            if run["status"] in TERMINAL or (not closing and not active):
                raise _reject("dag_run_unavailable")
            yield db, run

    @activity.defn(name="durable.dag.resolve.v1")
    async def resolve(self, graph: DagCall) -> DagDefinition:
        async with self._transaction(graph, lock=False) as (db, run):
            definition = self.registry.definition(run["product_code"], graph.definition)
            self._validate_inputs(graph.inputs)
            if graph.parent is not None:
                self._validate_inputs({"parent": graph.parent})
                active = await db.scalar(text("""
                    SELECT 1 FROM agent_run_nodes WHERE tenant_id=:tenant AND run_id=:run
                    AND node_execution_id=:parent AND node_version=:version AND status='running'
                """), {**_params(graph.run), "parent": UUID(graph.parent), "version": definition.name})
                if active is None:
                    raise _reject("dag_parent_unavailable")
            return definition

    @staticmethod
    def _validate_inputs(inputs: dict[str, str]) -> None:
        try:
            for value in inputs.values():
                if str(UUID(value)) != value:
                    raise ValueError
        except (ValueError, AttributeError) as exc:
            raise _reject("dag_requires_opaque_references") from exc

    def _validate(self, call: NodeCall, run: RowMapping, *, kind: str | None = None) -> None:
        definition = self.registry.definition(run["product_code"], call.graph.definition)
        if call.node not in definition.nodes or (kind and call.node.kind != kind):
            raise _reject("dag_node_version_mismatch")
        self._validate_inputs(call.inputs)

    @staticmethod
    def _args(call: NodeCall) -> dict[str, Any]:
        return {**_params(call.graph.run), "id": call.execution_id, "key": "dag/" + str(call.execution_id),
                "version": call.node.target, "input": digest(asdict(call)).hex()}

    async def _row(self, db: AsyncSession, call: NodeCall) -> RowMapping:
        args = self._args(call)
        await db.execute(text("""
            INSERT INTO agent_run_nodes(tenant_id,run_id,node_execution_id,node_key,node_version,status,input_ref)
            VALUES (:tenant,:run,:id,:key,:version,'scheduled',:input) ON CONFLICT (tenant_id,node_execution_id)
            DO NOTHING
        """), args)
        row = (await db.execute(text("""
            SELECT n.*,c.state,c.state_sha256,c.schema_version FROM agent_run_nodes n
            LEFT JOIN agent_checkpoints c ON (c.tenant_id,c.checkpoint_id)=(n.tenant_id,n.checkpoint_id)
            WHERE n.tenant_id=:tenant AND n.run_id=:run AND n.node_execution_id=:id FOR UPDATE OF n
        """), args)).mappings().one()
        if row["input_ref"] != args["input"] or row["node_version"] != call.node.target:
            raise _reject("dag_identity_conflict")
        return row

    @staticmethod
    def _completed(row: RowMapping) -> str:
        state = row["state"]
        if (row["schema_version"] != _SCHEMA or not isinstance(state, dict)
                or bytes(row["state_sha256"]) != digest(state)
                or state.get("output") != row["output_ref"] or state.get("input") != row["input_ref"]
                or state.get("execution") != str(row["node_execution_id"])):
            raise _reject("dag_checkpoint_corrupt")
        return str(row["output_ref"])

    async def _claim(self, call: NodeCall, *, child: bool) -> tuple[str, int]:
        attempt = activity.info().attempt
        async with self._transaction(call.graph) as (db, run):
            self._validate(call, run, kind="child" if child else "read")
            row = await self._row(db, call)
            if row["status"] == "completed":
                return self._completed(row), int(row["fencing_token"])
            if child and row["status"] == "running":
                return "", int(row["fencing_token"])
            if row["status"] not in {"scheduled", "running"} or attempt <= row["attempt"]:
                raise _reject("dag_node_fenced")
            fence = int(row["fencing_token"]) + 1
            await db.execute(text("""
                UPDATE agent_run_nodes SET status='running',attempt=:attempt,fencing_token=:fence,
                started_at=coalesce(started_at,now()) WHERE tenant_id=:tenant AND run_id=:run AND node_execution_id=:id
            """), {**self._args(call), "attempt": attempt, "fence": fence})
            if child:
                event = {"type": "SUBAGENT_STARTED", "name": call.node.target, "subagentRunId": str(call.execution_id)}
                if call.graph.parent:
                    event["parentSubagentRunId"] = call.graph.parent
                await _emit(db, call.graph.run, [event])
            return "", fence

    @activity.defn(name="durable.dag.open-child.v1")
    async def open_child(self, call: NodeCall) -> str:
        prior, _ = await self._claim(call, child=True)
        return prior

    @activity.defn(name="durable.dag.execute.v1")
    async def execute(self, call: NodeCall) -> str:
        async with _heartbeats():
            prior, fence = await self._claim(call, child=False)
            if prior:
                return prior
            async with self._transaction(call.graph, lock=False, readonly=True) as (db, run):
                reader = self.registry.reader(run["product_code"], call.node.target)
                output = await reader(db, call, run["principal_id"])
            if not isinstance(output, UUID):
                raise _reject("dag_requires_opaque_references")
            return await self._save(call, str(output), fence)

    @activity.defn(name="durable.dag.finish.v1")
    async def finish(self, call: NodeCall, output: str) -> str:
        # One child execution per deterministic Workflow ID; an open-child retry reuses the first claim.
        return await self._save(call, output, 1)

    async def _save(self, call: NodeCall, output: str, fence: int) -> str:
        self._validate_inputs({"output": output})
        async with self._transaction(call.graph) as (db, run):
            self._validate(call, run)
            row = await self._row(db, call)
            if row["status"] == "completed":
                return self._completed(row)
            if row["status"] != "running" or row["fencing_token"] != fence:
                raise _reject("dag_node_fenced")
            args = self._args(call)
            if call.node.kind == "child":
                seq = (await _emit(db, call.graph.run, [
                    {"type": "SUBAGENT_FINISHED", "subagentRunId": str(call.execution_id)},
                ]))[-1]
            else:
                seq = await db.scalar(text("""
                    SELECT latest_seq_id FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread
                """), args)
            state = {"execution": str(call.execution_id), "definition": call.graph.definition, "node": call.node.key,
                     "target": call.node.target, "parent": call.graph.parent, "input": args["input"], "output": output}
            checkpoint = uuid4()
            args.update(ck=checkpoint, seq=seq, uri=f"checkpoint/{checkpoint}", schema=_SCHEMA, output=output,
                        hash=digest(state), state=encoded(state))
            await db.execute(text("""
                INSERT INTO agent_checkpoints(tenant_id,checkpoint_id,run_id,node_execution_id,through_seq_id,
                    state_ref,schema_version,code_version,state_sha256,state)
                VALUES (:tenant,:ck,:run,:id,:seq,:uri,:schema,'2.1',:hash,CAST(:state AS jsonb))
            """), args)
            await db.execute(text("""
                UPDATE agent_run_nodes SET status='completed',output_ref=:output,checkpoint_id=:ck,completed_at=now()
                WHERE tenant_id=:tenant AND run_id=:run AND node_execution_id=:id
            """), args)
            return output

    @activity.defn(name="durable.dag.fail.v1")
    async def fail(self, call: NodeCall, status: str) -> None:
        if status not in {"failed", "cancelled"}:
            raise _reject("dag_status_invalid")
        async with self._transaction(call.graph, closing=True) as (db, run):
            self._validate(call, run)
            row = await self._row(db, call)
            if row["status"] in {"completed", "failed", "cancelled"}:
                return
            if row["status"] == "running" and call.node.kind == "child":
                await _emit(db, call.graph.run, [{"type": "SUBAGENT_ERROR", "subagentRunId": str(call.execution_id),
                                                  "code": status, "message": f"Subagent {status}"}])
            await db.execute(text("""
                UPDATE agent_run_nodes SET status=:status,last_error=:status,completed_at=now(),
                fencing_token=fencing_token+1 WHERE tenant_id=:tenant AND run_id=:run AND node_execution_id=:id
            """), {**self._args(call), "status": status})
