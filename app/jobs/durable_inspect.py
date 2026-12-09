"""Read-only operational inspection of a single active tenant/thread."""

import argparse
import asyncio
import hashlib
import json
import re
import sys
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.durable.protocol import CONTRACTS
from app.infrastructure.durable.ledger import canonical_bytes, set_tenant

MAX_ROWS = 100
VERIFY_BYTES = 4 * 1024 * 1024
WORKFLOW_ID = re.compile(r"aidrobe-run-[a-f0-9]{64}\Z")
KNOWN_STATES = frozenset({
    "accepted", "scheduled", "pending", "running", "waiting_external", "cancel_requested", "cancelled",
    "retry_wait", "completed", "failed", "manual_review", "interrupted", "in_flight", "reserved",
    "pending_sync", "reconciling", "confirmed", "rejected", "no_effect", "unknown", "compensating", "compensated",
    "dispatched", "delivery_unknown", "provider_pending", "provider_absent", "provider_rejected",
    "invalid_receipt", "compensation_unknown", "compensation_rejected",
    "dispatching", "response_received", "retrieved", "consumed", "unavailable",
})
EVENT_TYPES = frozenset(json.loads((CONTRACTS / "ag-ui/1.0/schema.json").read_text(encoding="utf-8"))
                        ["$defs"]["EventType"]["enum"])
PUBLIC_SNAPSHOT_COLUMNS = """
    through_seq_id,projection_version,encode(projection_sha256,'hex') AS checksum,
    jsonb_array_length(messages_projection) AS messages,
    jsonb_array_length(COALESCE(state_projection #> '{aidrobe,item_ids}','[]'::jsonb)) AS item_count
"""


class InspectionError(Exception):
    pass


def _alias(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _status(value: str | None) -> str | None:
    return value if value is None or value in KNOWN_STATES else "other"


async def inspect(
    factory: async_sessionmaker[AsyncSession], tenant: UUID, thread: str, after: int | None,
    limit: int, verify: bool,
) -> dict[str, Any]:
    if not 1 <= limit <= MAX_ROWS or not thread or len(thread.encode()) > 512:
        raise InspectionError("invalid_scope_or_limit")
    async with factory.begin() as db:
        # Do this before the first tenant or table query. Even an accidental write
        # from a future helper is rejected by PostgreSQL for the whole transaction.
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await db.execute(text("SET LOCAL statement_timeout = '5s'"))
        await set_tenant(db, tenant)
        args: dict[str, Any] = {"tenant": tenant, "thread": thread, "limit": limit}
        scope = (await db.execute(text("""
            SELECT latest_seq_id,archived_through_seq,lease_epoch FROM agent_threads
            WHERE tenant_id=:tenant AND thread_id=:thread AND status='active'
        """), args)).mappings().one_or_none()
        if scope is None:
            raise InspectionError("thread_unavailable")
        high, floor = int(scope["latest_seq_id"]), int(scope["archived_through_seq"])
        start = max(floor, high - limit) if after is None else after
        if not floor <= start <= high:
            raise InspectionError("cursor_expired" if start < floor else "cursor_ahead")
        end = min(start + limit, high)
        args.update(start=start, end=end, verify=verify, budget=VERIFY_BYTES)
        frames = (await db.execute(text("""
            WITH page AS (
                SELECT seq_id,run_id,event_type,created_at,payload_sha256,payload,
                    sum(CASE WHEN :verify THEN pg_column_size(payload)::bigint + octet_length(payload::text) ELSE 0 END)
                        OVER (ORDER BY seq_id) AS bytes_through
                FROM agent_event_log WHERE tenant_id=:tenant AND thread_id=:thread
                    AND seq_id>:start AND seq_id<=:end
            )
            SELECT seq_id,run_id,event_type,created_at,payload_sha256,
                CASE WHEN :verify AND bytes_through<=:budget THEN payload END AS sample
            FROM page ORDER BY seq_id
        """), args)).mappings().all()
        if len(frames) != end - start or any(row["seq_id"] != start + i for i, row in enumerate(frames, 1)):
            raise InspectionError("ledger_sequence_mismatch")
        events = []
        for row in frames:
            payload = row["sample"]
            checksum = bytes(row["payload_sha256"])
            matched = None if payload is None else hashlib.sha256(canonical_bytes(payload)).digest() == checksum
            if matched is False:
                raise InspectionError("ledger_checksum_mismatch")
            events.append({"seq": str(row["seq_id"]), "run": _alias(row["run_id"]),
                           "event": row["event_type"] if row["event_type"] in EVENT_TYPES else "unknown",
                           "occurred_at": row["created_at"].isoformat(), "sha256": checksum.hex(),
                           "verified": matched})
        snapshot = (await db.execute(text(f"""
            SELECT {PUBLIC_SNAPSHOT_COLUMNS} FROM agent_thread_snapshots
            WHERE tenant_id=:tenant AND thread_id=:thread ORDER BY through_seq_id DESC LIMIT 1
        """), args)).mappings().one_or_none()
        runs = (await db.execute(text("""
            SELECT r.run_id,r.status,r.workflow_id,r.workflow_run_ref,r.start_seq_id,r.end_seq_id,
                NULLIF(r.total_cost_microunits,0) AS recorded_cost,
                CASE WHEN c.state->>'total_tokens' ~ '^[0-9]{1,15}$' AND jsonb_typeof(c.state->'total_tokens')='number'
                     THEN (c.state->>'total_tokens')::bigint END AS recorded_total_tokens
            FROM agent_runs r LEFT JOIN LATERAL (
                SELECT state FROM agent_checkpoints
                WHERE tenant_id=r.tenant_id AND run_id=r.run_id AND state->>'next'='narrate'
                ORDER BY through_seq_id DESC LIMIT 1
            ) c ON true
            WHERE r.tenant_id=:tenant AND r.thread_id=:thread ORDER BY r.created_at DESC,r.run_id LIMIT :limit
        """), args)).mappings().all()
        nodes = (await db.execute(text("""
            SELECT n.run_id,n.node_execution_id,n.status,n.attempt,n.checkpoint_id FROM agent_run_nodes n
            JOIN agent_runs r ON (n.tenant_id,n.run_id)=(r.tenant_id,r.run_id)
            WHERE r.tenant_id=:tenant AND r.thread_id=:thread
            ORDER BY n.started_at DESC NULLS LAST,n.node_execution_id LIMIT :limit
        """), args)).mappings().all()
        tools = (await db.execute(text("""
            SELECT e.run_id,e.tool_execution_id,e.tool_name,e.status,e.reconciliation_status,e.attempt
            FROM agent_tool_executions e JOIN agent_runs r ON (e.tenant_id,e.run_id)=(r.tenant_id,r.run_id)
            WHERE r.tenant_id=:tenant AND r.thread_id=:thread
            ORDER BY e.started_at DESC NULLS LAST,e.tool_execution_id LIMIT :limit
        """), args)).mappings().all()
        provider_requests = (await db.execute(text("""
            SELECT p.run_id,p.request_attempt_id,p.provider,p.model,p.response_model,p.operation,p.status,
                p.client_request_id,p.provider_request_id,p.response_id,p.stored,p.http_status,p.tokens_used,
                p.created_at,p.response_received_at,p.retrieved_at
            FROM agent_provider_requests p JOIN agent_runs r
              ON (p.tenant_id,p.run_id)=(r.tenant_id,r.run_id)
            WHERE r.tenant_id=:tenant AND r.thread_id=:thread
            ORDER BY p.created_at DESC,p.request_attempt_id LIMIT :limit
        """), args)).mappings().all()
        commits = (await db.execute(text("""
            SELECT run_id,domain_commit_id,status,jsonb_array_length(domain_revisions) AS aggregate_count
            FROM agent_domain_commits WHERE tenant_id=:tenant AND thread_id=:thread
            ORDER BY updated_at DESC,domain_commit_id LIMIT :limit
        """), args)).mappings().all()
        return {
            "tenant": str(tenant), "thread_sha256": _alias(thread), "lease_epoch": scope["lease_epoch"],
            "online_after": str(floor), "high_water": str(high), "after": str(start), "through": str(end),
            "more_events": end < high, "max_rows_per_section": limit, "events": events,
            "snapshot": None if snapshot is None else {
                "through_seq_id": str(snapshot["through_seq_id"]), "stored_sha256": snapshot["checksum"],
                "message_count": snapshot["messages"], "wardrobe_item_count": snapshot["item_count"],
            },
            "runs": [{"run": _alias(r["run_id"]), "status": _status(r["status"]),
                      "workflow_id": r["workflow_id"] if WORKFLOW_ID.fullmatch(r["workflow_id"]) else None,
                      "execution_ref": _execution_ref(r["workflow_run_ref"]),
                      "start_seq_id": str(r["start_seq_id"]) if r["start_seq_id"] is not None else None,
                      "end_seq_id": str(r["end_seq_id"]) if r["end_seq_id"] is not None else None,
                      "recorded_cost_microunits": r["recorded_cost"],
                      "ask_provider_or_estimate_tokens": r["recorded_total_tokens"]} for r in runs],
            "nodes": [{"run": _alias(n["run_id"]), "id": str(n["node_execution_id"]), "status": _status(n["status"]),
                       "attempt": n["attempt"], "checkpoint": str(n["checkpoint_id"]) if n["checkpoint_id"] else None}
                      for n in nodes],
            "tools": [{"run": _alias(t["run_id"]), "id": str(t["tool_execution_id"]),
                       "tool": t["tool_name"] if t["tool_name"] == "aidrobe.ask" else "other",
                       "status": _status(t["status"]), "reconciliation": _status(t["reconciliation_status"]),
                       "attempt": t["attempt"]} for t in tools],
            "provider_requests": [{
                "run": _alias(p["run_id"]), "attempt": str(p["request_attempt_id"]),
                "provider": p["provider"] if p["provider"] in {"openai", "qwen"} else "other",
                "model": p["model"][:128], "response_model": p["response_model"][:128]
                    if p["response_model"] else None,
                "operation": p["operation"] if p["operation"] in {"ask", "tool_round", "polish_reason", "retrieve"}
                    else "other",
                "status": _status(p["status"]),
                "client_request_id": p["client_request_id"][:256] if p["client_request_id"] else None,
                "provider_request_id": p["provider_request_id"][:256] if p["provider_request_id"] else None,
                "response_id": p["response_id"][:256] if p["response_id"] else None,
                "stored": bool(p["stored"]), "http_status": p["http_status"], "tokens_used": p["tokens_used"],
                "created_at": p["created_at"].isoformat(),
                "response_received_at": p["response_received_at"].isoformat()
                    if p["response_received_at"] else None,
                "retrieved_at": p["retrieved_at"].isoformat() if p["retrieved_at"] else None,
            } for p in provider_requests],
            "domain_commits": [{"run": _alias(c["run_id"]), "id": str(c["domain_commit_id"]),
                                "status": _status(c["status"]), "aggregate_count": c["aggregate_count"]}
                               for c in commits],
        }


def _execution_ref(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--after-seq", type=int)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--verify", action="store_true", help="Verify payload digests within the bounded page.")
    args = parser.parse_args()
    try:
        from app.infrastructure.persistence.session import AsyncSessionLocal

        result = asyncio.run(inspect(
            AsyncSessionLocal, args.tenant, args.thread, args.after_seq, args.limit, args.verify,
        ))
    except InspectionError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        raise SystemExit(2) from None
    except (SQLAlchemyError, ValueError):
        # Connection and SQL errors can contain bound data or connection strings.
        print('{"error":"inspection_unavailable"}', file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

