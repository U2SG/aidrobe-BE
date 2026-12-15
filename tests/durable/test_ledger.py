import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.application.durable.control import Refusal
from app.application.users.durable_data import erase_durable_data
from app.infrastructure.durable import archive_replay, domain_outbox
from app.infrastructure.durable.archive import archive_prefix, prune_verified
from app.infrastructure.durable.archive_erasures import erase_sealed_thread
from app.infrastructure.durable.delivery import _claim, _finish, redrive_dead_head, stream_key, subscribe
from app.infrastructure.durable.domain_inbox import ingest_receipt
from app.infrastructure.durable.ledger import (
    ExpiredCursor,
    LedgerIntegrityError,
    PendingEvent,
    ThreadUnavailable,
    append,
    append_batch,
    materialize_snapshot,
    read_page,
    set_tenant,
)
from app.infrastructure.durable.retention_pressure import Policy, sample
from app.jobs.durable_retention import prepare_one, prune_one


async def _seed(session: AsyncSession, owner: UUID, thread: str = "thread", run: str = "r") -> UUID:
    await set_tenant(session, owner)
    args = {"owner": owner, "thread": thread, "run": run, "workflow": str(uuid4())}
    await session.execute(text("INSERT INTO users (id) VALUES (:owner) ON CONFLICT DO NOTHING"), args)
    generation: UUID = (await session.execute(text("""
        INSERT INTO agent_threads(tenant_id,thread_id,product_code,owner_id,home_region)
        VALUES (:owner,:thread,'aidrobe',:owner,'local') RETURNING thread_generation
    """), args)).scalar_one()
    await session.execute(text("""
        INSERT INTO agent_runs(tenant_id,thread_id,run_id,principal_id,idempotency_key,request_fingerprint,
                               workflow_id,status,run_input)
        VALUES (:owner,:thread,:run,:owner,'x',repeat('0',64),:workflow,'accepted','{}')
    """), args)
    return generation


def _start() -> PendingEvent:
    return PendingEvent("r", {"type": "RUN_STARTED", "threadId": "thread", "runId": "r"})


async def test_atomic_append_rollback_and_parallel_ranges(postgres_url: str) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    owner = uuid4()
    try:
        async with factory.begin() as db:
            await _seed(db, owner)
            assert await append(db, owner, "thread", _start()) == 1
        with pytest.raises(IntegrityError):
            async with factory.begin() as db:
                await append_batch(db, owner, "thread", [
                    PendingEvent("r", {"type": "STEP_STARTED", "stepName": "valid"}),
                    PendingEvent("other-run", {"type": "STEP_STARTED", "stepName": "wrong thread"}),
                ])

        async def produce(index: int) -> list[int]:
            async with factory.begin() as db:
                return await append_batch(db, owner, "thread", [
                    PendingEvent("r", {"type": kind, "stepName": str(index)})
                    for kind in ("STEP_STARTED", "STEP_FINISHED")
                ])

        ranges = await asyncio.gather(*(produce(i) for i in range(8)))
        assert sorted(n for batch in ranges for n in batch) == list(range(2, 18))
        assert all(b - a == 1 for a, b in ranges)
        async with factory() as db:
            rows = await read_page(db, owner, "thread", 0)
            assert [row.seq_id for row in rows] == list(range(1, 18))
            count = await db.scalar(text("SELECT count(*) FROM agent_event_outbox WHERE tenant_id=:o"), {"o": owner})
            assert count == 17
            with pytest.raises(ThreadUnavailable):
                await read_page(db, uuid4(), "thread", 0)
        lease = await _claim(factory, "worker-1", owner)
        assert lease and lease.seq_id == 1
        assert await _claim(factory, "worker-2", owner) is None
        async with factory.begin() as db:
            await db.execute(text("UPDATE agent_thread_dispatch_state SET lease_until=now() WHERE tenant_id=:o"),
                             {"o": owner})
        replacement = await _claim(factory, "worker-2", owner)
        assert replacement and replacement.token > lease.token and replacement.seq_id == 1
        assert not await _finish(factory, lease, None)
        assert await _finish(factory, replacement, None)
        next_lease = await _claim(factory, "worker-2", owner)
        assert next_lease and next_lease.seq_id == 2
        async with factory.begin() as db:
            await db.execute(text("UPDATE agent_thread_dispatch_state SET lease_until=now() WHERE tenant_id=:o"),
                             {"o": owner})
            await db.execute(text("""
                UPDATE agent_event_outbox SET attempts=11 WHERE tenant_id=:o AND thread_id='thread' AND seq_id=2
            """), {"o": owner})
        last_try = await _claim(factory, "worker-3", owner)
        assert last_try and await _finish(factory, last_try, "RedisError")
        assert await _claim(factory, "worker-3", owner) is None
        assert not await redrive_dead_head(factory, owner, "thread", last_try.thread_generation, 3)
        assert not await redrive_dead_head(factory, owner, "thread", uuid4(), 2)
        assert await redrive_dead_head(factory, owner, "thread", last_try.thread_generation, 2)
        retried = await _claim(factory, "worker-3", owner)
        assert retried and retried.seq_id == 2 and retried.attempts == 13
        assert await _finish(factory, retried, None)
        stream = subscribe(factory, None, owner, "thread", 15)
        assert (await anext(stream)).seq_id == 16
        assert (await anext(stream)).seq_id == 17
        await stream.aclose()
    finally:
        await engine.dispose()


class LockedTestStore:
    authority = "test://archive"

    def __init__(self) -> None:
        self.data = b""

    async def put_locked(self, key: str, data: bytes) -> str:
        self.data = data
        return "v1"

    async def read_locked(self, key: str, version: str) -> bytes:
        assert version == "v1"
        return self.data


async def test_retention_gate_measures_real_pg_and_requires_fresh_scoped_storage(
    postgres_url: str, tmp_path: Path,
) -> None:
    pg = create_async_engine(postgres_url)
    factory = async_sessionmaker(pg)
    tenant = uuid4()
    store = LockedTestStore()
    retention = timedelta(days=1)
    sample_path = tmp_path / "observed.json"
    # These limits exercise the disposable database. They are not production defaults.
    policy = Policy(max_wal_bytes_per_second=1e12, max_relation_ops_per_second=1e12, direct_replicas=[],
                    max_replay_lag_bytes=0, max_partition_dead_tuples=100000, max_due_vacuum_age_seconds=86400,
                    max_device_iops=1000, max_partition_bloat_percent=30, max_external_age_seconds=60)
    try:
        async with factory.begin() as db:
            generation = await _seed(db, tenant)
            await append(db, tenant, "thread", _start())
            await db.execute(text("""
                UPDATE agent_event_log SET created_at=now()-interval '2 days' WHERE tenant_id=:t
            """), {"t": tenant})
            await db.execute(text("""
                UPDATE agent_thread_dispatch_state SET last_dispatched_seq=1 WHERE tenant_id=:t
            """), {"t": tenant})
        result = await prepare_one(factory, store, tenant, "thread", generation, retention)
        assert result["status"] == "manifest_available"
        raw = await sample(factory, tenant, "thread", generation)
        assert raw["wal_bytes"] >= 0 and raw["ops"] >= 0 and raw["dead"] >= 0
        observation = {"thread_generation": str(generation), "partition": raw["partition"],
                       "postmaster_started_at": raw["boot"].isoformat(),
                       "observed_at": datetime.now(UTC).isoformat(), "device_iops": 1001, "partition_bloat_percent": 0}
        sample_path.write_text(json.dumps(observation), encoding="utf-8")
        absent = policy.model_copy(update={"direct_replicas": ["expected-standby"]})
        report = await prune_one(factory, store, tenant, "thread", generation, retention, 1, absent, sample_path)
        assert report["status"] == "paused" and report["removed"] == 0
        assert set(report["pressure"]["reasons"]) >= {"device_iops", "replica_unavailable"}
        observation.update(device_iops=0, observed_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat())
        sample_path.write_text(json.dumps(observation), encoding="utf-8")
        stale = await prune_one(factory, store, tenant, "thread", generation, retention, 1, policy, sample_path)
        assert stale["pressure"]["reasons"] == ["unusable_storage_sample"] and stale["removed"] == 0
        observation.update(observed_at=datetime.now(UTC).isoformat(), device_iops=500)
        sample_path.write_text(json.dumps(observation), encoding="utf-8")
        result = await prune_one(factory, store, tenant, "thread", generation, retention, 64, policy, sample_path)
        assert result["removed"] == 1 and result["pressure"]["allowed"]
        assert 1 <= result["pressure"]["batch_row_budget"] <= 32
        assert result["pressure"]["wal_bytes_per_second"] >= 0
        assert result["pressure"]["relation_ops_per_second"] >= 0
    finally:
        await pg.dispose()


async def test_same_thread_id_after_clear_fences_old_readers_and_dispatchers(postgres_url: str) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine)
    owner = uuid4()
    try:
        async with factory.begin() as db:
            first = await _seed(db, owner)
            await append(db, owner, "thread", _start())
        stream = subscribe(factory, None, owner, "thread", 0, thread_generation=first)
        assert (await anext(stream)).seq_id == 1
        old = await _claim(factory, "dispatcher", owner)
        async with factory.begin() as db:
            await erase_durable_data(db, owner)
            new = await _seed(db, owner)
            await append_batch(db, owner, "thread", [_start(), PendingEvent("r", {
                "type": "STEP_STARTED", "stepName": "new-data",
            })])
        current = await _claim(factory, "dispatcher", owner)
        assert old and current and current.token == old.token and current.seq_id == old.seq_id
        assert stream_key(owner, "thread", first) != stream_key(owner, "thread", new)
        assert not await _finish(factory, old, None)
        assert await _finish(factory, current, None)
        with pytest.raises(ThreadUnavailable):
            await anext(stream)
        async with factory() as db:
            assert len(await read_page(db, owner, "thread", 0, thread_generation=new)) == 2
    finally:
        await engine.dispose()


async def test_non_owner_cannot_register_another_tenants_thread(db_session: AsyncSession) -> None:
    # db_session rolls its outer testcontainer transaction back, including
    # this NOLOGIN test role and its grants. No application grants change.
    first, second = uuid4(), uuid4()
    role = "consumer_" + uuid4().hex
    await db_session.execute(text(f"CREATE ROLE {role} NOLOGIN NOBYPASSRLS"))
    await db_session.execute(text(f"GRANT INSERT ON agent_threads TO {role}"))
    await db_session.execute(text(f"SET LOCAL ROLE {role}"))
    await set_tenant(db_session, first)
    with pytest.raises(DBAPIError) as denied:
        async with db_session.begin_nested():
            await db_session.execute(text("""
                INSERT INTO agent_threads(tenant_id,thread_id,product_code,owner_id,home_region)
                VALUES (:other,'foreign','aidrobe',:other,'local')
            """), {"other": second})
    assert getattr(denied.value.orig, "sqlstate", None) == "42501"


async def test_release_held_account_deletes_only_original_sealed_threads(postgres_url: str) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine)
    owner = uuid4()
    args = {"t": owner}
    try:
        async with factory.begin() as db:
            await _seed(db, owner)
            await db.execute(text("INSERT INTO agent_tenant_retention(tenant_id,legal_hold) VALUES(:t,true)"), args)
            await erase_durable_data(db, owner)
            await _seed(db, owner, "after-clear", "next")
            assert not await erase_sealed_thread(db, owner, "test://archive")
            await db.execute(text("UPDATE agent_tenant_retention SET legal_hold=false WHERE tenant_id=:t"), args)
            assert await erase_sealed_thread(db, owner, "test://archive")
            assert not await erase_sealed_thread(db, owner, "test://archive")
            assert list(await db.scalars(text("SELECT thread_id FROM agent_threads WHERE tenant_id=:t"), args)) == [
                "after-clear"
            ]
    finally:
        await engine.dispose()


async def test_verified_upload_cannot_attach_to_recreated_thread(postgres_url: str) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine)
    owner = uuid4()
    args = {"t": owner}

    class ClearDuringUpload(LockedTestStore):
        async def put_locked(self, key: str, data: bytes) -> str:
            async with factory.begin() as db:
                await erase_durable_data(db, owner)
                await _seed(db, owner)
            return await super().put_locked(key, data)

    try:
        async with factory.begin() as db:
            await _seed(db, owner)
            await append(db, owner, "thread", _start())
            await db.execute(text("UPDATE agent_event_log SET created_at=now()-interval '2 days' WHERE tenant_id=:t"),
                             args)
        assert await archive_prefix(factory, ClearDuringUpload(), owner, "thread", timedelta(days=1)) is None
        async with factory() as db:
            await set_tenant(db, owner)
            assert await db.scalar(text("SELECT count(*) FROM agent_archive_manifests WHERE tenant_id=:t"), args) == 0
            assert await db.scalar(text("SELECT object_version FROM agent_archive_erasures WHERE tenant_id=:t"),
                                   args) == "v1"
    finally:
        await engine.dispose()


async def test_inbox_serializes_shared_aggregate_across_threads_and_rejects_superseded_card(
    postgres_url: str,
) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine)
    owner = uuid4()

    def state_for(aggregate: str) -> dict[str, Any]:
        commit = {"id": str(uuid4()), "status": "pending_sync", "domain_revisions": [
            {"aggregate_type": "outfit", "aggregate_id": aggregate, "revision": 1}
        ]}
        return {"aidrobe": {"item_ids": []}, "com.example.durable": {"projection_version": 1, "domain_commit": commit}}

    try:
        async with factory.begin() as db:
            generations = {key: await _seed(db, owner, key, key) for key in ("one", "two")}
        states = {key: state_for("same-outfit") for key in generations}

        async def send(thread: str, receipt: str, state: dict[str, Any]) -> None:
            async with factory.begin() as db:
                await ingest_receipt(db, owner, thread, thread, 0, receipt, state,
                                     thread_generation=generations[thread])

        results = await asyncio.gather(*(send(key, key, states[key]) for key in generations), return_exceptions=True)
        assert sum(result is None for result in results) == 1
        assert [exc.code for exc in results if isinstance(exc, Refusal)] == ["stale_revision"]
        winner = list(generations)[results.index(None)]
        await send(winner, winner, states[winner])
        await send(winner, "new-card", state_for("another-outfit"))
        old_state = states[winner]
        old_state["com.example.durable"]["domain_commit"]["status"] = "confirmed"
        with pytest.raises(Refusal, match="Reconcile") as refused:
            await send(winner, "late-confirmation", old_state)
        assert refused.value.code == "projection_superseded"
        async with factory() as db:
            await set_tenant(db, owner)
            assert await db.scalar(text("SELECT count(*) FROM agent_event_log WHERE tenant_id=:t"), {"t": owner}) == 2
            assert await db.scalar(text("SELECT count(*) FROM agent_domain_inbox WHERE tenant_id=:t"),
                                   {"t": owner}) == 2
    finally:
        await engine.dispose()


async def test_independent_source_commit_reconciliation_and_lost_platform_ack(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # postgres_url belongs to the session's disposable PostgresContainer.
    # Independent databases exercise the actual two-transaction boundary.
    owner = uuid4()
    pg = create_async_engine(postgres_url)
    database = "domain_" + owner.hex
    async with pg.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.exec_driver_sql(f"CREATE DATABASE {database}")
    source_pg = create_async_engine(make_url(postgres_url).set(database=database))
    source = async_sessionmaker(source_pg)
    platform = async_sessionmaker(pg)
    commit = str(uuid4())

    def projection(status: str) -> dict[str, Any]:
        return {"aidrobe": {"item_ids": []}, "com.example.durable": {"projection_version": 1, "domain_commit": {
            "id": commit, "status": status, "domain_revisions": [
                {"aggregate_type": "outfit", "aggregate_id": "X", "revision": 1}
            ],
        }}}

    try:
        async with source_pg.begin() as conn:
            path = Path(__file__).resolve().parents[2] / "docs/implementation/domain-source-outbox.sql"
            for statement in path.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    await conn.exec_driver_sql(statement)
            await conn.exec_driver_sql("CREATE TABLE outfit_revisions (id text PRIMARY KEY, revision bigint NOT NULL)")
        async with platform.begin() as db:
            generation = await _seed(db, owner)

        async def domain_write(db: AsyncSession) -> None:
            await db.execute(text("INSERT INTO outfit_revisions(id,revision) VALUES ('X',1)"))
            await domain_outbox.enqueue_receipt(db, owner, "thread", generation, "retired-run", 0,
                                                "source-write", projection("pending_sync"))

        with pytest.raises(ValueError, match="rollback"):
            async with source.begin() as db:
                await domain_write(db)
                raise ValueError("domain rollback")
        assert await domain_outbox.relay_one(source, platform, owner) == "idle"
        async with source.begin() as db:
            await domain_write(db)
            await domain_outbox.enqueue_receipt(db, owner, "thread", generation, "r", 0,
                                                "authority-confirmed", projection("confirmed"))
        assert await domain_outbox.relay_one(source, platform, owner) == "needs_reconciliation"
        assert await domain_outbox.relay_one(source, platform, owner) == "idle"
        async with source.begin() as db:
            assert await db.scalar(text("SELECT revision FROM outfit_revisions WHERE id='X'")) == 1
            await domain_outbox.redrive_receipt(
                db, owner, "source-write", thread="thread", thread_generation=generation,
                authoritative_state=projection("pending_sync"), delivery_run="r", epoch=0,
            )

        async def lose_ack(*args: Any) -> bool:
            return False

        with monkeypatch.context() as patch:
            patch.setattr(domain_outbox, "_finish", lose_ack)
            assert await domain_outbox.relay_one(source, platform, owner) == "lease_lost"
        async with platform() as db:
            await set_tenant(db, owner)
            count = await db.scalar(text("SELECT count(*) FROM agent_domain_inbox WHERE tenant_id=:t"), {"t": owner})
            assert count == 1
        async with source.begin() as db:
            await set_tenant(db, owner)
            await db.execute(text("""
                UPDATE durable_domain_outbox SET lease_until=now() WHERE tenant_id=:t AND receipt_id='source-write'
            """), {"t": owner})
        assert await domain_outbox.relay_one(source, platform, owner) == "delivered"
        assert await domain_outbox.relay_one(source, platform, owner) == "delivered"
        assert await domain_outbox.relay_one(source, platform, owner) == "idle"
        async with platform() as db:
            events = await read_page(db, owner, "thread", 0)
            states = [event.payload["snapshot"]["com.example.durable"]["domain_commit"]["status"] for event in events]
            assert states == ["pending_sync", "confirmed"]
        other_commit = str(uuid4())
        async with source.begin() as db:
            await db.execute(text("UPDATE outfit_revisions SET revision=2 WHERE id='X' AND revision=1"))
            for status in ("pending_sync", "confirmed"):
                snapshot = projection(status)
                change = snapshot["com.example.durable"]["domain_commit"]
                change.update(id=other_commit)
                change["domain_revisions"][0]["revision"] = 2
                await domain_outbox.enqueue_receipt(db, owner, "thread", generation, None, 0,
                                                    "independent-" + status, snapshot)
        assert await domain_outbox.relay_one(source, platform, owner) == "delivered"
        assert await domain_outbox.relay_one(source, platform, owner) == "delivered"
        async with platform() as db:
            await set_tenant(db, owner)
            commands = list(await db.scalars(text("""
                SELECT payload->>'mode' FROM agent_command_outbox WHERE tenant_id=:t AND command_type='start'
            """), {"t": owner}))
            assert commands == ["domain_sync"]
            assert await db.scalar(text("SELECT count(*) FROM ask_sessions WHERE user_id=:t"), {"t": owner}) == 0
            owned = list(await db.scalars(text("""
                SELECT DISTINCT run_id FROM agent_event_log WHERE tenant_id=:t AND domain_commit_id=:c
            """), {"t": owner, "c": UUID(other_commit)}))
            assert len(owned) == 1 and owned[0] != "r"
    finally:
        await source_pg.dispose()
        await pg.dispose()


async def test_archive_checks_snapshot_integrity_scope_hold_and_retention(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    owner = uuid4()
    store = LockedTestStore()
    retention = timedelta(days=30)

    async def pressure_ok() -> bool:
        return True

    try:
        async with factory.begin() as db:
            await _seed(db, owner)
            await append_batch(db, owner, "thread", [
                _start(), PendingEvent("r", {"type": "RUN_FINISHED", "threadId": "thread", "runId": "r"}),
            ])
            await db.execute(text("UPDATE agent_event_log SET created_at=now()-interval '31 days' WHERE tenant_id=:o"),
                             {"o": owner})
            await db.execute(text("UPDATE agent_thread_dispatch_state SET last_dispatched_seq=2 WHERE tenant_id=:o"),
                             {"o": owner})
        manifest = await archive_prefix(factory, store, owner, "thread", retention)
        assert manifest

        async def prune() -> int:
            return await prune_verified(factory, store, manifest, retention=retention, pressure_ok=pressure_ok)

        assert await prune() == 0
        async with factory.begin() as db:
            snap = await materialize_snapshot(db, owner, "thread")
            assert snap["through_seq_id"] == 2
            assert snap["recovery_projection"]["runs"]["r"]["status"] == "completed"
            await db.execute(text("UPDATE agent_threads SET legal_hold=true WHERE tenant_id=:o"), {"o": owner})
        assert await prune() == 0
        async with factory.begin() as db:
            await db.execute(text("UPDATE agent_threads SET legal_hold=false WHERE tenant_id=:o"), {"o": owner})
        original = store.data
        store.data = b"tampered"
        with pytest.raises(LedgerIntegrityError):
            await prune()
        store.data = original
        assert await prune_verified(factory, store, manifest, retention=retention,
                                    pressure_ok=pressure_ok, rows_per_second=1) == 1
        async with factory.begin() as db:
            await set_tenant(db, owner)
            await db.execute(text("""
                UPDATE agent_threads SET next_prune_at=now()+interval '2 minutes' WHERE tenant_id=:o
            """), {"o": owner})
        assert await prune() == 0
        async with factory.begin() as db:
            await set_tenant(db, owner)
            await db.execute(text("UPDATE agent_threads SET next_prune_at=now() WHERE tenant_id=:o"), {"o": owner})
            await db.execute(text("""
                UPDATE agent_event_log SET payload=jsonb_set(payload,'{outcome}','{"type":"cancelled"}')
                WHERE tenant_id=:o AND thread_id='thread' AND seq_id=2
            """), {"o": owner})
        with pytest.raises(LedgerIntegrityError, match="source differ"):
            await prune()
        async with factory.begin() as db:
            await set_tenant(db, owner)
            with pytest.raises(LedgerIntegrityError, match="checksum mismatch"):
                await read_page(db, owner, "thread", 1)
            assert await db.scalar(text("SELECT archived_through_seq FROM agent_threads WHERE tenant_id=:o"),
                                   {"o": owner}) == 1
            await db.execute(text("""
                UPDATE agent_event_log SET payload=payload-'outcome'
                WHERE tenant_id=:o AND thread_id='thread' AND seq_id=2
            """), {"o": owner})
        assert await prune() == 1
        monkeypatch.setattr(archive_replay, "ArchiveVersionReader", lambda authority: store)
        recovered = await archive_replay.read_archived_page(factory, owner, "thread", 0, 2, 1)
        assert [event.payload["type"] for event in recovered] == ["RUN_STARTED"]
        with pytest.raises(Refusal):
            await archive_replay.read_archived_page(factory, uuid4(), "thread", 0, 2, 1)
        async with factory() as db:
            with pytest.raises(ExpiredCursor):
                await read_page(db, owner, "thread", 0)
            assert (await materialize_snapshot(db, owner, "thread"))["through_seq_id"] == 2
    finally:
        await engine.dispose()
