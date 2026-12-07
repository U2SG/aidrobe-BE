"""Trusted, version-pinned workflow definitions. Temporal history contains references only."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import NAMESPACE_URL, UUID, uuid5

from app.application.durable.runtime import RunRef

_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,79}")
_VERSIONED = re.compile(r"[a-z][a-z0-9_.-]{0,79}/[1-9][0-9]{0,8}")


@dataclass(frozen=True)
class DagNode:
    key: str
    target: str
    kind: str = "read"
    needs: tuple[str, ...] = ()
    timeout_seconds: int = 30
    activity_attempts: int = 3


@dataclass(frozen=True)
class DagDefinition:
    product: str
    name: str
    nodes: tuple[DagNode, ...]
    output: str

    def order(self) -> tuple[DagNode, ...]:
        if not _VERSIONED.fullmatch(self.name) or not _NAME.fullmatch(self.product):
            raise ValueError("invalid DAG identity")
        keys = {node.key for node in self.nodes}
        if len(keys) != len(self.nodes) or self.output not in keys:
            raise ValueError("invalid DAG output or duplicate node")
        for node in self.nodes:
            if (not _NAME.fullmatch(node.key) or not _VERSIONED.fullmatch(node.target)
                    or node.kind not in {"read", "child", "aidrobe_decision"}
                    or not 1 <= node.timeout_seconds <= 86400 or not 1 <= node.activity_attempts <= 100
                    or len(set(node.needs)) != len(node.needs) or not keys.issuperset(node.needs)):
                raise ValueError("invalid DAG node")
        ordered: list[DagNode] = []
        done: set[str] = set()
        while len(done) < len(keys):
            ready = [node for node in self.nodes if node.key not in done and done.issuperset(node.needs)]
            if not ready:
                raise ValueError("cyclic DAG")
            ordered.extend(ready)
            done.update(node.key for node in ready)
        return tuple(ordered)


AIDROBE_DECISION = DagDefinition(
    "aidrobe", "aidrobe.decision/1", (DagNode("ask", "aidrobe.ask/1", "aidrobe_decision", timeout_seconds=240),),
    "ask",
)


@dataclass(frozen=True)
class DagCall:
    run: RunRef
    definition: str
    parent: str | None = None
    inputs: dict[str, str] = field(default_factory=dict)

    @property
    def workflow_id(self) -> str:
        if self.parent is None:
            return self.run.workflow_id
        return f"{self.run.workflow_id}/dag/{self.parent}"


@dataclass(frozen=True)
class NodeCall:
    graph: DagCall
    node: DagNode
    inputs: dict[str, str]

    @property
    def execution_id(self) -> UUID:
        graph = self.graph
        identity = (graph.run.tenant_id, graph.run.workflow_id, graph.parent, graph.definition, self.node.key)
        return uuid5(NAMESPACE_URL, json.dumps(identity, separators=(",", ":")))


async def run_dag(
    definition: DagDefinition, execute: Callable[[DagNode, dict[str, str]], Awaitable[str]],
    inputs: dict[str, str],
) -> str:
    """Every execute callback in a Workflow schedules a Temporal command. Edges carry opaque outputs."""
    tasks: dict[str, asyncio.Task[str]] = {}

    async def after_dependencies(node: DagNode) -> str:
        upstream = {key: await asyncio.shield(tasks[key]) for key in node.needs} if node.needs else inputs
        return await execute(node, upstream)

    try:
        for node in definition.order():
            tasks[node.key] = asyncio.create_task(after_dependencies(node))
        await asyncio.gather(*tasks.values())
        return tasks[definition.output].result()
    finally:
        for task in tasks.values():
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
