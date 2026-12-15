"""Durable thread, run, event delivery and retention tables.

Revision ID: 0062_durable_ledger
Revises: 0061_album_import_batches
"""

from alembic import op

revision = "0062_durable_ledger"
down_revision = "0061_album_import_batches"
branch_labels = None
depends_on = None

_TABLES = {
    "agent_tenant_retention": """
        tenant_id uuid PRIMARY KEY, legal_hold boolean NOT NULL DEFAULT false, archive_authority text
    """,
    "agent_archive_erasure_receipts": """
        tenant_id uuid NOT NULL, key_digest bytea NOT NULL, version_digest bytea NOT NULL,
        status text NOT NULL CHECK(status IN ('held','retained','retry','erased')),
        next_attempt_at timestamptz NOT NULL, checked_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id,key_digest,version_digest)
    """,
    "agent_threads": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, product_code varchar(64) NOT NULL,
        thread_generation uuid NOT NULL DEFAULT gen_random_uuid(),
        owner_id uuid NOT NULL, home_region varchar(32) NOT NULL,
        latest_seq_id bigint NOT NULL DEFAULT 0 CHECK (latest_seq_id >= 0),
        archived_through_seq bigint NOT NULL DEFAULT 0 CHECK (archived_through_seq BETWEEN 0 AND latest_seq_id),
        lease_epoch bigint NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
        status varchar(24) NOT NULL DEFAULT 'active', legal_hold boolean NOT NULL DEFAULT false, next_prune_at timestamptz NOT NULL DEFAULT now(),
        created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id,thread_id)
    """,
    "agent_runs": """
        tenant_id uuid NOT NULL, run_id text NOT NULL, thread_id text NOT NULL, principal_id uuid NOT NULL,
        parent_run_id text, resumed_from_run_id text, idempotency_key varchar(160) NOT NULL,
        request_fingerprint char(64) NOT NULL, workflow_id varchar(255) NOT NULL, workflow_run_ref varchar(255),
        run_input jsonb NOT NULL, status varchar(32) NOT NULL, outcome_code varchar(64),
        domain_preconditions jsonb NOT NULL DEFAULT '[]', start_seq_id bigint, end_seq_id bigint,
        prompt_tokens bigint NOT NULL DEFAULT 0, completion_tokens bigint NOT NULL DEFAULT 0,
        total_cost_microunits bigint NOT NULL DEFAULT 0, created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
        PRIMARY KEY (tenant_id,run_id), UNIQUE (tenant_id,thread_id,run_id),
        UNIQUE (tenant_id,thread_id,principal_id,idempotency_key), UNIQUE (workflow_id),
        FOREIGN KEY (tenant_id,thread_id) REFERENCES agent_threads ON DELETE CASCADE
    """,
    "agent_thread_mutation_leases": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, owner_run_id text NOT NULL,
        fencing_token bigint NOT NULL, lease_expires_at timestamptz NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id,thread_id),
        FOREIGN KEY (tenant_id,thread_id,owner_run_id) REFERENCES agent_runs (tenant_id,thread_id,run_id) ON DELETE CASCADE
    """,
    "agent_aggregate_leases": """
        tenant_id uuid NOT NULL, product_code varchar(64) NOT NULL, aggregate_type varchar(96) NOT NULL,
        aggregate_id varchar(200) NOT NULL, owner_run_id text NOT NULL, fencing_token bigint NOT NULL,
        lease_expires_at timestamptz NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id,product_code,aggregate_type,aggregate_id),
        FOREIGN KEY (tenant_id,owner_run_id) REFERENCES agent_runs ON DELETE CASCADE
    """,
    "agent_event_log": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, seq_id bigint NOT NULL CHECK(seq_id > 0),
        run_id text NOT NULL, subagent_run_id text, event_type varchar(48) NOT NULL,
        protocol_version varchar(16) NOT NULL DEFAULT '1.0', domain_commit_id uuid,
        payload jsonb NOT NULL CHECK (payload ? 'type' AND payload->>'type' = event_type),
        payload_sha256 bytea NOT NULL CHECK (octet_length(payload_sha256) = 32),
        classification varchar(24) NOT NULL DEFAULT 'internal', created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id,thread_id,seq_id),
        FOREIGN KEY (tenant_id,thread_id,run_id) REFERENCES agent_runs (tenant_id,thread_id,run_id) ON DELETE CASCADE
    """,
    "agent_event_domain_refs": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, seq_id bigint NOT NULL, domain_commit_id uuid NOT NULL,
        product_code varchar(64) NOT NULL, aggregate_type varchar(96) NOT NULL, aggregate_id varchar(200) NOT NULL,
        revision bigint NOT NULL CHECK(revision >= 0),
        PRIMARY KEY (tenant_id,thread_id,seq_id,aggregate_type,aggregate_id),
        FOREIGN KEY (tenant_id,thread_id,seq_id) REFERENCES agent_event_log ON DELETE CASCADE
    """,
    "agent_event_outbox": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, seq_id bigint NOT NULL,
        dispatch_status varchar(24) NOT NULL DEFAULT 'pending' CHECK(dispatch_status IN ('pending','retry','dispatched','dead')),
        attempts integer NOT NULL DEFAULT 0, next_attempt_at timestamptz NOT NULL DEFAULT now(),
        locked_by varchar(128), locked_until timestamptz, dispatched_at timestamptz, last_error text,
        created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (tenant_id,thread_id,seq_id),
        FOREIGN KEY (tenant_id,thread_id,seq_id) REFERENCES agent_event_log ON DELETE CASCADE
    """,
    "agent_thread_dispatch_state": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, last_dispatched_seq bigint NOT NULL DEFAULT 0,
        lease_owner varchar(128), lease_until timestamptz, fencing_token bigint NOT NULL DEFAULT 0,
        updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (tenant_id,thread_id),
        FOREIGN KEY (tenant_id,thread_id) REFERENCES agent_threads ON DELETE CASCADE
    """,
    "agent_command_outbox": """
        command_id uuid PRIMARY KEY, tenant_id uuid NOT NULL, thread_id text NOT NULL, run_id text NOT NULL,
        command_type varchar(32) NOT NULL, payload jsonb NOT NULL, status varchar(24) NOT NULL DEFAULT 'pending',
        attempts integer NOT NULL DEFAULT 0, next_attempt_at timestamptz NOT NULL DEFAULT now(),
        locked_by text, locked_until timestamptz, fencing_token bigint NOT NULL DEFAULT 0, last_error text,
        dispatched_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id,run_id,command_type),
        FOREIGN KEY (tenant_id,thread_id,run_id) REFERENCES agent_runs (tenant_id,thread_id,run_id) ON DELETE CASCADE
    """,
    "agent_projection_heads": """
        tenant_id uuid NOT NULL,thread_id text NOT NULL, through_seq_id bigint NOT NULL, projection jsonb NOT NULL,
        PRIMARY KEY (tenant_id,thread_id), FOREIGN KEY (tenant_id,thread_id) REFERENCES agent_threads ON DELETE CASCADE
    """,
    "agent_thread_snapshots": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, through_seq_id bigint NOT NULL CHECK(through_seq_id >= 0),
        projection_version varchar(64) NOT NULL, domain_watermarks jsonb NOT NULL DEFAULT '{}',
        state_projection jsonb NOT NULL, messages_projection jsonb NOT NULL, projection_sha256 bytea NOT NULL,
        recovery_projection jsonb, created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id,thread_id,through_seq_id),
        FOREIGN KEY (tenant_id,thread_id) REFERENCES agent_threads ON DELETE CASCADE
    """,
    "agent_archive_manifests": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, first_seq bigint NOT NULL, last_seq bigint NOT NULL,
        object_key text NOT NULL, object_version text NOT NULL, archive_sha256 bytea NOT NULL,
        verified_at timestamptz NOT NULL DEFAULT now(), CHECK (first_seq > 0 AND last_seq >= first_seq),
        PRIMARY KEY (tenant_id,thread_id,first_seq),
        FOREIGN KEY (tenant_id,thread_id) REFERENCES agent_threads ON DELETE CASCADE
    """,
    "agent_archive_replay_heads": """
        tenant_id uuid NOT NULL, thread_id text NOT NULL, through_seq_id bigint NOT NULL CHECK(through_seq_id > 0),
        snapshot jsonb NOT NULL, snapshot_sha256 bytea NOT NULL CHECK(octet_length(snapshot_sha256)=32),
        PRIMARY KEY (tenant_id,thread_id),
        FOREIGN KEY (tenant_id,thread_id) REFERENCES agent_threads ON DELETE CASCADE
    """,
}

_INDEXES = (
    "CREATE INDEX idx_agent_threads_owner ON agent_threads (tenant_id, owner_id, updated_at DESC)",
    "CREATE INDEX idx_agent_threads_product ON agent_threads (tenant_id, product_code, updated_at DESC)",
    "CREATE INDEX idx_agent_runs_thread ON agent_runs (tenant_id,thread_id,created_at DESC)",
    "CREATE INDEX idx_agent_runs_status ON agent_runs (tenant_id,status,updated_at)",
    "CREATE INDEX idx_event_log_run ON agent_event_log (tenant_id,run_id,seq_id)",
    "CREATE INDEX idx_event_log_created ON agent_event_log USING brin (created_at)",
    "CREATE INDEX idx_event_log_type ON agent_event_log (tenant_id,event_type,created_at)",
    "CREATE INDEX idx_event_domain_refs_aggregate ON agent_event_domain_refs (tenant_id,product_code,aggregate_type,aggregate_id,revision)",
    "CREATE INDEX idx_event_outbox_pending ON agent_event_outbox (next_attempt_at,created_at) WHERE dispatch_status IN ('pending','retry')",
    "CREATE INDEX idx_command_outbox_pending ON agent_command_outbox (next_attempt_at,created_at) WHERE status IN ('pending','retry')",
)


def _isolate(table: str) -> None:
    scope = "tenant_id = nullif(current_setting('durable.tenant_id',true),'')::uuid"
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY durable_tenant ON {table} USING ({scope}) WITH CHECK ({scope})")


def upgrade() -> None:
    for table, columns in _TABLES.items():
        partition = " PARTITION BY HASH (thread_id)" if table == "agent_event_log" else ""
        op.execute(f"CREATE TABLE {table} ({columns}){partition}")
        _isolate(table)
        if partition:
            for remainder in range(32):
                child = f"agent_event_log_p{remainder:02}"
                op.execute(f"CREATE TABLE {child} PARTITION OF {table} FOR VALUES WITH (MODULUS 32, REMAINDER {remainder})")
                _isolate(child)
    for statement in _INDEXES:
        op.execute(statement)


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
