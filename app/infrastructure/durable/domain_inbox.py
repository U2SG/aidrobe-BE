"""Trusted domain relay port. Call in the caller's platform transaction.

Source adapters authenticate their domain outbox and read back the authoritative
revision before invoking this port. The client and the model have no route here.
"""
import hashlib
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.durable.control import Refusal, json_text
from app.application.durable.projections import may_transition, validate_projection
from app.infrastructure.durable.control import require_home, thread_record
from app.infrastructure.durable.ledger import PendingEvent, append, canonical_bytes


async def ingest_receipt(
    db: AsyncSession, tenant: UUID, thread: str, delivery_run: str, epoch: int, receipt_id: str,
    state: dict[str, Any], *, thread_generation: UUID,
) -> None:
    # Relays may continue a batch after rejecting one receipt. Roll back its
    # commit, inbox and projection together even when the outer session survives.
    async with db.begin_nested():
        await _ingest_receipt(db, tenant, thread, delivery_run, epoch, receipt_id, state, thread_generation)


async def _ingest_receipt(
    db: AsyncSession, tenant: UUID, thread: str, delivery_run: str, epoch: int, receipt_id: str,
    state: dict[str, Any], thread_generation: UUID,
) -> None:
    if not receipt_id or len(receipt_id.encode("utf-8")) > 512:
        raise Refusal(422, "invalid_receipt_id", "Invalid source receipt identifier")
    try:
        state = validate_projection(state)
    except ValueError as exc:
        raise Refusal(422, "invalid_projection", "Invalid domain receipt projection") from exc
    commit = state["com.example.durable"].get("domain_commit")
    if not commit:
        raise Refusal(422, "invalid_commit", "Missing authority receipt")
    try:
        commit_id = UUID(commit["id"])
    except ValueError as exc:
        raise Refusal(422, "invalid_commit", "Expected a platform commit identifier") from exc
    revisions = commit["domain_revisions"]
    aggregates = {(v["aggregate_type"], v["aggregate_id"]) for v in revisions}
    if len(aggregates) != len(revisions):
        raise Refusal(422, "duplicate_aggregate", "Each aggregate must have one revision per commit")
    args = {"tenant": tenant, "thread": thread, "run": delivery_run, "commit": commit_id,
            "receipt": receipt_id, "status": commit["status"], "revs": json_text(commit["domain_revisions"])}
    row = await thread_record(db, tenant, thread, lock=True)
    require_home(row["home_region"])
    if row["thread_generation"] != thread_generation:
        raise Refusal(409, "fenced", "Domain relay lost ownership")
    # The Thread lock cannot serialize the same receipt, commit or aggregate
    # arriving at two different Threads. Sort ALL locks so multi-aggregate
    # receipts with differing input order acquire them in the same order.
    lock_names = [["receipt", receipt_id], ["commit", str(commit_id)]]
    lock_names.extend(["aggregate", kind, key] for kind, key in aggregates)
    lock_keys = sorted({int.from_bytes(hashlib.sha256(canonical_bytes(
        ["durable.domain", str(tenant), "aidrobe", *name]
    )).digest()[:8], "big", signed=True) for name in lock_names})
    for lock_key in lock_keys:
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    digest = hashlib.sha256(canonical_bytes([thread, state])).digest()
    seen = await db.scalar(text("""
        SELECT payload_sha256 FROM agent_domain_inbox
        WHERE tenant_id=:tenant AND product_code='aidrobe' AND receipt_id=:receipt
    """), args)
    if seen is not None:
        if bytes(seen) != digest:
            raise Refusal(409, "receipt_conflict", "Receipt ID identifies another payload")
        return
    if row["lease_epoch"] != epoch:
        raise Refusal(409, "fenced", "Domain relay lost ownership")
    active = await db.scalar(text("""
        SELECT status FROM agent_runs WHERE tenant_id=:tenant AND principal_id=:tenant AND thread_id=:thread
          AND run_id=:run FOR UPDATE
    """), args)
    if active not in {"running", "accepted"}:
        raise Refusal(409, "new_run_required", "Deliver late receipts through a new reconciliation Run")
    existing = (await db.execute(text("""
        SELECT thread_id,product_code,status,domain_revisions FROM agent_domain_commits
        WHERE tenant_id=:tenant AND domain_commit_id=:commit FOR UPDATE
    """), args)).mappings().one_or_none()
    if existing and (existing["thread_id"] != thread or existing["product_code"] != "aidrobe"
                     or existing["domain_revisions"] != commit["domain_revisions"]):
        raise Refusal(409, "commit_conflict", "Immutable commit identity changed")
    if not may_transition(existing["status"] if existing else None, commit["status"]):
        raise Refusal(409, "illegal_commit_transition", "Invalid authority transition")
    if existing:
        prior = await db.scalar(text("""
            SELECT projection FROM agent_projection_heads WHERE tenant_id=:tenant AND thread_id=:thread
        """), args)
        prior_commit = (prior or {}).get("com.example.durable", {}).get("domain_commit", {})
        if prior_commit.get("id") != str(commit_id):
            raise Refusal(409, "projection_superseded", "Reconcile the current Thread projection")
        if prior["aidrobe"] != state["aidrobe"]:
            raise Refusal(409, "commit_conflict", "The original domain projection is immutable")
    # Check authority before touching the commit, so a rejected receipt
    # cannot leave a partially applied status when the caller handles a refusal.
    for revision in revisions:
        highest = await db.scalar(text("""
            SELECT max(r.revision) FROM agent_domain_commits c,
                LATERAL jsonb_to_recordset(c.domain_revisions)
                AS r(aggregate_type text,aggregate_id text,revision bigint)
            WHERE c.tenant_id=:tenant AND c.product_code='aidrobe' AND c.domain_commit_id<>:commit
              AND c.status<>'failed' AND r.aggregate_type=:aggregate_type AND r.aggregate_id=:aggregate_id
        """), {**args, **revision})
        if highest is not None and highest >= revision["revision"]:
            raise Refusal(409, "stale_revision", "Reconcile against the current authority before publishing")
    if not existing:
        await db.execute(text("""
            INSERT INTO agent_domain_commits (tenant_id,domain_commit_id,thread_id,run_id,product_code,status,
                domain_revisions) VALUES (:tenant,:commit,:thread,:run,'aidrobe',:status,CAST(:revs AS jsonb))
        """), args)
    else:
        await db.execute(text("""
            UPDATE agent_domain_commits SET status=:status,updated_at=now()
            WHERE tenant_id=:tenant AND domain_commit_id=:commit
        """), args)
    await db.execute(text("""
        INSERT INTO agent_domain_inbox (tenant_id,product_code,receipt_id,payload_sha256,domain_commit_id)
        VALUES (:tenant,'aidrobe',:receipt,:digest,:commit)
    """), {**args, "digest": digest})
    seq = await append(db, tenant, thread, PendingEvent(delivery_run, {"type": "STATE_SNAPSHOT", "snapshot": state},
                                                        commit_id), expected_epoch=epoch)
    if commit["domain_revisions"]:
        await db.execute(text("""
            INSERT INTO agent_event_domain_refs (tenant_id,thread_id,seq_id,domain_commit_id,product_code,
                aggregate_type,aggregate_id,revision)
            VALUES (:tenant,:thread,:seq,:commit,'aidrobe',:aggregate_type,:aggregate_id,:revision)
        """), [{**args, **rev, "seq": seq} for rev in commit["domain_revisions"]])
