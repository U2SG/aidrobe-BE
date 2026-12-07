"""Compare one Run index to Temporal and the public ledger, without replaying work."""

import argparse
import asyncio
import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from app.application.durable.control import TERMINAL, Refusal
from app.infrastructure.durable.control import require_home, run_record, thread_record
from app.infrastructure.durable.ledger import canonical_bytes


@dataclass(frozen=True)
class Execution:
    history_id: str
    state: str
    outcome: str | None = None


@dataclass(frozen=True)
class Comparison:
    action: str
    temporal: str | None
    index: str
    ledger: str | None = None


async def describe(client: Client, workflow_id: str) -> Execution | None:
    timeout = timedelta(seconds=5)
    try:
        latest = await client.get_workflow_handle(workflow_id).describe(rpc_timeout=timeout)
        if not latest.status:
            return Execution(latest.run_id, "UNKNOWN")
        outcome = None
        if latest.status == WorkflowExecutionStatus.COMPLETED:
            # Pin the observed execution when reading its result. A Temporal
            # completed status alone also covers a Run that returned "failed".
            handle = client.get_workflow_handle(workflow_id, run_id=latest.run_id)
            result = await handle.result(follow_runs=False, rpc_timeout=timeout)
            if isinstance(result, str) and result in TERMINAL:
                outcome = result
        return Execution(latest.run_id, latest.status.name, outcome)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return None
        raise


async def reconcile(
    factory: async_sessionmaker[AsyncSession], lookup: Callable[[str], Awaitable[Execution | None]],
    tenant: UUID, thread: str, run: str, *, apply: bool = False,
) -> Comparison:
    async with factory.begin() as db:
        first = await run_record(db, tenant, run)
        if first["thread_id"] != thread:
            raise Refusal(404, "run_unavailable", "Run unavailable")
    execution = await lookup(first["workflow_id"])
    async with factory.begin() as db:
        if not apply:
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        scope = await thread_record(db, tenant, thread, lock=apply)
        current = await run_record(db, tenant, run, lock=apply)
        index = str(current["status"])
        if (scope["thread_generation"] != first["thread_generation"] or current["thread_id"] != thread
                or current["workflow_id"] != first["workflow_id"]):
            return Comparison("instance_changed", None, index)
        if execution is None:
            return Comparison("history_unavailable", None, index)
        args = {"tenant": tenant, "thread": thread, "run": run}
        event = (await db.execute(text("""
            SELECT seq_id, payload, payload_sha256, created_at FROM agent_event_log
            WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
              AND event_type IN ('RUN_FINISHED','RUN_ERROR') ORDER BY seq_id DESC LIMIT 1
        """), args)).mappings().one_or_none()
        state = execution.state
        if event is None:
            action = "in_progress" if state in {"RUNNING", "PAUSED", "CONTINUED_AS_NEW"} else "terminal_evidence_needed"
            return Comparison(action, state, index)
        payload = event["payload"]
        if hashlib.sha256(canonical_bytes(payload)).digest() != event["payload_sha256"]:
            return Comparison("ledger_checksum_mismatch", state, index)
        if payload["type"] == "RUN_ERROR":
            terminal: str | None = "failed"
        else:
            terminal = {"success": "completed", "interrupt": "interrupted", "cancelled": "cancelled"}.get(
                payload.get("outcome", {}).get("type", "success")
            )
        if state != "COMPLETED" or terminal is None or execution.outcome != terminal:
            return Comparison("verify_execution_history", state, index, terminal)
        if (index == terminal and current["end_seq_id"] == event["seq_id"] and current["finished_at"] is not None
                and current["workflow_run_ref"] == execution.history_id):
            return Comparison("consistent", state, index, terminal)
        if not apply:
            return Comparison("index_repair_available", state, index, terminal)
        require_home(scope["home_region"])
        # Never infer a product outcome code, billing receipt or successful
        # external effect from a Workflow status. Only repair derived fields.
        await db.execute(text("""
            UPDATE agent_runs SET outcome_code=CASE WHEN status=:terminal THEN outcome_code ELSE NULL END,
                status=:terminal, end_seq_id=:seq, workflow_run_ref=:history,
                finished_at=coalesce(finished_at,:closed), updated_at=now()
            WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
        """), {**args, "terminal": terminal, "seq": event["seq_id"], "history": execution.history_id,
               "closed": event["created_at"]})
        return Comparison("index_repaired", state, terminal, terminal)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--apply", action="store_true", help="Repair matching terminal index fields")
    args = parser.parse_args()

    async def inspect() -> Comparison:
        from app.infrastructure.persistence.session import AsyncSessionLocal

        client = await Client.connect(os.environ.get("TEMPORAL_ADDRESS", "localhost:7233"),
                                      namespace=os.environ.get("TEMPORAL_NAMESPACE", "default"))
        return await reconcile(AsyncSessionLocal, lambda key: describe(client, key), args.tenant,
                               args.thread, args.run, apply=args.apply)

    try:
        result = asyncio.run(inspect())
    except Refusal as exc:
        raise SystemExit(exc.code) from None
    except Exception as exc:
        # Connection and DB exception messages can contain credentials or bound data.
        raise SystemExit(f"reconciliation_unavailable ({type(exc).__name__})") from None
    print(json.dumps(asdict(result)))
    if result.action not in {"consistent", "in_progress", "index_repaired"}:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
