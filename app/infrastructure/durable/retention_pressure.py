"""Measure pressure on a PostgreSQL primary before one Thread's retention batch."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.durable.ledger import set_tenant


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    max_wal_bytes_per_second: float = Field(ge=0)
    max_relation_ops_per_second: float = Field(ge=0)
    direct_replicas: list[str]
    max_replay_lag_bytes: int = Field(ge=0)
    max_partition_dead_tuples: int = Field(ge=0)
    max_due_vacuum_age_seconds: int = Field(gt=0)
    max_device_iops: float = Field(ge=0)
    max_partition_bloat_percent: float = Field(ge=0, le=100)
    max_external_age_seconds: int = Field(gt=0, le=300)


class StorageSample(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    thread_generation: UUID
    partition: str
    postmaster_started_at: AwareDatetime
    observed_at: AwareDatetime
    device_iops: float = Field(ge=0)
    partition_bloat_percent: float = Field(ge=0, le=100)


def read_bounded(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("retention input exceeds size limit")
    return data


async def sample(
    factory: async_sessionmaker[AsyncSession], tenant: UUID, thread: str, generation: UUID,
) -> dict[str, Any]:
    async with factory() as db:
        await set_tenant(db, tenant)
        await db.execute(text("SET LOCAL statement_timeout = '3s'"))
        row = (await db.execute(text("""
            WITH leaf AS (
              SELECT e.tableoid AS oid FROM agent_threads t JOIN agent_event_log e
                ON (e.tenant_id,e.thread_id,e.seq_id)=(t.tenant_id,t.thread_id,t.archived_through_seq+1)
              WHERE t.tenant_id=:tenant AND t.thread_id=:thread AND t.thread_generation=:generation
                AND t.status='active'
            ), io AS (
              SELECT sum(coalesce(reads,0)+coalesce(writes,0)+coalesce(extends,0)) AS ops,
                     max(stats_reset) AS io_reset FROM pg_stat_io WHERE object='relation'
            )
            SELECT clock_timestamp() AS sampled_at, pg_postmaster_start_time() AS boot,
                   pg_has_role(current_user,'pg_read_all_stats','USAGE') AS visible,
                   current_setting('track_counts')='on' AS tracking,
                   current_setting('autovacuum')='on' AND coalesce(options.enabled,'true')::boolean AS autovacuum,
                   wal.wal_bytes,wal.stats_reset AS wal_reset,io.ops,io.io_reset,
                   s.relname AS partition,s.n_dead_tup AS dead,
                   s.n_dead_tup > coalesce(options.threshold,current_setting('autovacuum_vacuum_threshold'))::numeric
                      + coalesce(options.factor,current_setting('autovacuum_vacuum_scale_factor'))::numeric
                        * greatest(c.reltuples,0) AS vacuum_due,
                   extract(epoch FROM clock_timestamp()-greatest(s.last_vacuum,s.last_autovacuum)) AS vacuum_age,
                   EXISTS(SELECT 1 FROM pg_stat_progress_vacuum v WHERE v.datid=catalog.oid AND v.relid=c.oid)
                      AS vacuum_running
            FROM leaf JOIN pg_class c ON c.oid=leaf.oid JOIN pg_stat_user_tables s ON c.oid=s.relid
            CROSS JOIN pg_stat_wal wal CROSS JOIN io JOIN pg_database catalog ON catalog.datname=current_database()
            LEFT JOIN LATERAL (
                SELECT max(option_value) FILTER (WHERE option_name='autovacuum_enabled') AS enabled,
                       max(option_value) FILTER (WHERE option_name='autovacuum_vacuum_threshold') AS threshold,
                       max(option_value) FILTER (WHERE option_name='autovacuum_vacuum_scale_factor') AS factor
                FROM pg_options_to_table(c.reloptions)
            ) options ON true
            WHERE NOT pg_is_in_recovery()
        """), {"tenant": tenant, "thread": thread, "generation": generation})).mappings().one_or_none()
        if row is None or not row["visible"] or not row["tracking"] or not row["autovacuum"]:
            raise ValueError("primary, scoped partition or monitoring statistics unavailable")
        replicas = (await db.execute(text("""
            SELECT application_name,state,pg_wal_lsn_diff(pg_current_wal_lsn(),replay_lsn) AS lag
            FROM pg_stat_replication ORDER BY application_name,pid
        """))).mappings().all()
        return {**row, "replicas": replicas}


async def measure_pressure(
    factory: async_sessionmaker[AsyncSession], tenant: UUID, thread: str, generation: UUID,
    policy: Policy, storage_sample: Path,
) -> dict[str, Any]:
    try:
        before = await sample(factory, tenant, thread, generation)
        # PostgreSQL cumulative statistics are flushed periodically. Separate
        # transactions avoid reusing a statistics snapshot or holding a connection.
        await asyncio.sleep(2)
        after = await sample(factory, tenant, thread, generation)
        storage = StorageSample.model_validate_json(await asyncio.to_thread(read_bounded, storage_sample))
        age = (datetime.now(UTC) - storage.observed_at).total_seconds()
        if (storage.thread_generation != generation or storage.partition != after["partition"]
                or storage.postmaster_started_at != after["boot"]
                or not 0 <= age <= policy.max_external_age_seconds):
            return {"allowed": False, "reasons": ["unusable_storage_sample"]}
        elapsed = (after["sampled_at"] - before["sampled_at"]).total_seconds()
        if (not 1 <= elapsed <= 10 or any(before[k] != after[k] for k in ("boot", "wal_reset", "io_reset", "partition"))
                or any(after[k] is None or before[k] is None or after[k] < before[k] for k in ("wal_bytes", "ops"))):
            return {"allowed": False, "reasons": ["discontinuous_counters"]}
        wal_rate = float(after["wal_bytes"] - before["wal_bytes"]) / elapsed
        ops_rate = float(after["ops"] - before["ops"]) / elapsed
        reasons = []
        if wal_rate > policy.max_wal_bytes_per_second:
            reasons.append("wal_rate")
        if ops_rate > policy.max_relation_ops_per_second:
            reasons.append("relation_io_rate")
        max_lag = 0
        for observation in (before, after):
            replicas = observation["replicas"]
            names = [r["application_name"] for r in replicas]
            if (sorted(names) != sorted(policy.direct_replicas) or len(set(names)) != len(names)
                    or any(r["state"] != "streaming" or r["lag"] is None or r["lag"] < 0 for r in replicas)):
                reasons.append("replica_unavailable")
                continue
            max_lag = max(max_lag, max((int(r["lag"]) for r in replicas), default=0))
        if max_lag > policy.max_replay_lag_bytes:
            reasons.append("replica_lag")
        if after["dead"] > policy.max_partition_dead_tuples:
            reasons.append("dead_tuples")
        vacuum_age = None if after["vacuum_age"] is None else float(after["vacuum_age"])
        if after["vacuum_running"] or (after["vacuum_due"] and (
            vacuum_age is None or vacuum_age > policy.max_due_vacuum_age_seconds
        )):
            reasons.append("vacuum_pressure")
        if storage.device_iops > policy.max_device_iops:
            reasons.append("device_iops")
        if storage.partition_bloat_percent > policy.max_partition_bloat_percent:
            reasons.append("partition_bloat")
        measurements = ((wal_rate, policy.max_wal_bytes_per_second), (ops_rate, policy.max_relation_ops_per_second),
                        (max_lag, policy.max_replay_lag_bytes), (after["dead"], policy.max_partition_dead_tuples),
                        (storage.device_iops, policy.max_device_iops),
                        (storage.partition_bloat_percent, policy.max_partition_bloat_percent))
        utilization = max((value / limit for value, limit in measurements if limit > 0), default=0.0)
        return {"allowed": not reasons, "reasons": sorted(set(reasons)), "partition": after["partition"],
                "available_fraction": max(0.0, 1.0 - utilization) if not reasons else 0.0,
                "wal_bytes_per_second": wal_rate, "relation_ops_per_second": ops_rate,
                "max_replay_lag_bytes": None if "replica_unavailable" in reasons else max_lag,
                "dead_tuples": after["dead"], "vacuum_due": after["vacuum_due"], "vacuum_age_seconds": vacuum_age,
                "device_iops": storage.device_iops, "partition_bloat_percent": storage.partition_bloat_percent}
    except (SQLAlchemyError, OSError, ValueError):
        return {"allowed": False, "reasons": ["measurement_unavailable"]}
