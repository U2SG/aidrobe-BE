"""Workflow engine boundaries. Only opaque references enter workflow history."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class RunRef:
    tenant_id: str
    thread_id: str
    run_id: str
    workflow_id: str
    epoch: int
    mode: str = "ask"


class WorkflowEnginePort(Protocol):
    async def start(self, ref: RunRef) -> None: ...

    async def cancel(self, workflow_id: str) -> None: ...


TERMINAL = frozenset({"completed", "failed", "interrupted", "cancelled"})

