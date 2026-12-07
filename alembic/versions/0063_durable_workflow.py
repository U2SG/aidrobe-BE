"""Durable workflow checkpoints, effects, interrupts and domain correlation."""

from alembic import op

revision = "0063_durable_runtime"
down_revision = "0062_durable_ledger"
branch_labels = None
depends_on = None

TABLES = (
    "agent_run_nodes", "agent_checkpoints", "agent_tool_executions",
    "agent_interrupts", "agent_thread_domains", "agent_domain_commits",
    "agent_domain_inbox", "agent_narratives",
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_run_nodes (
            tenant_id uuid NOT NULL, run_id text NOT NULL, node_execution_id uuid NOT NULL,
            node_key text NOT NULL, node_version text NOT NULL, status text NOT NULL CHECK (status IN
              ('pending','scheduled','running','waiting_external','retry_wait','completed','failed',
               'cancel_requested','cancelled','compensating','compensated','manual_review')),
            attempt integer NOT NULL DEFAULT 0, fencing_token bigint NOT NULL DEFAULT 0,
            input_ref text, output_ref text, checkpoint_id uuid, started_at timestamptz,
            completed_at timestamptz, last_error text,
            PRIMARY KEY (tenant_id,node_execution_id), UNIQUE (tenant_id,run_id,node_key),
            FOREIGN KEY (tenant_id,run_id) REFERENCES agent_runs (tenant_id,run_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE TABLE agent_checkpoints (
            tenant_id uuid NOT NULL, checkpoint_id uuid NOT NULL, run_id text NOT NULL,
            node_execution_id uuid, through_seq_id bigint NOT NULL CHECK (through_seq_id >= 0),
            state_ref text NOT NULL, schema_version text NOT NULL, code_version text NOT NULL,
            state_sha256 bytea NOT NULL, state jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id,checkpoint_id),
            FOREIGN KEY (tenant_id,run_id) REFERENCES agent_runs (tenant_id,run_id) ON DELETE CASCADE,
            FOREIGN KEY (tenant_id,node_execution_id) REFERENCES agent_run_nodes (tenant_id,node_execution_id)
        )
    """)
    op.execute("CREATE INDEX idx_agent_checkpoints_run ON agent_checkpoints(tenant_id,run_id,through_seq_id DESC)")
    op.execute("""
        CREATE TABLE agent_tool_executions (
            tenant_id uuid NOT NULL, tool_execution_id uuid NOT NULL, run_id text NOT NULL, tool_call_id text NOT NULL,
            product_code text NOT NULL, tool_name text NOT NULL, tool_version text NOT NULL, idempotency_key text NOT NULL,
            arguments_sha256 bytea NOT NULL, side_effect_class text NOT NULL, status text NOT NULL
            CHECK (status IN ('reserved','in_flight','completed','failed','manual_review','compensated')),
            provider_request_id text, result_ref text, result_sha256 bytea, attempt integer NOT NULL DEFAULT 0,
            started_at timestamptz, completed_at timestamptz, reconciliation_status text, last_error text,
            PRIMARY KEY (tenant_id,tool_execution_id), UNIQUE (tenant_id,run_id,tool_call_id),
            UNIQUE (tenant_id,product_code,tool_name,idempotency_key),
            FOREIGN KEY (tenant_id,run_id) REFERENCES agent_runs (tenant_id,run_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE TABLE agent_interrupts (
            tenant_id uuid NOT NULL, interrupt_id text NOT NULL, thread_id text NOT NULL, run_id text NOT NULL,
            user_id uuid NOT NULL, reason text NOT NULL, response_schema jsonb NOT NULL, context_ref text,
            context jsonb NOT NULL DEFAULT '{}'::jsonb, status text NOT NULL DEFAULT 'pending',
            resolution_payload jsonb, resolved_by uuid, resolved_at timestamptz, expires_at timestamptz NOT NULL,
            resume_run_id text, created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (tenant_id,interrupt_id),
            FOREIGN KEY (tenant_id,thread_id,run_id) REFERENCES agent_runs (tenant_id,thread_id,run_id) ON DELETE CASCADE,
            FOREIGN KEY (tenant_id,thread_id,resume_run_id) REFERENCES agent_runs (tenant_id,thread_id,run_id)
                DEFERRABLE INITIALLY DEFERRED
        )
    """)
    op.execute("CREATE INDEX idx_agent_interrupts_pending ON agent_interrupts(tenant_id,thread_id,expires_at) WHERE status='pending'")
    op.execute("""
        CREATE TABLE agent_thread_domains (
            tenant_id uuid NOT NULL, thread_id text NOT NULL, conversation_id uuid NOT NULL REFERENCES ask_conversations(id) ON DELETE CASCADE,
            PRIMARY KEY (tenant_id,thread_id), UNIQUE(conversation_id),
            FOREIGN KEY (tenant_id,thread_id) REFERENCES agent_threads(tenant_id,thread_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE TABLE agent_domain_commits (
            tenant_id uuid NOT NULL, domain_commit_id uuid NOT NULL, thread_id text NOT NULL, run_id text NOT NULL,
            product_code text NOT NULL, status text NOT NULL CHECK (status IN ('pending_sync','confirmed','reconciling','failed')),
            domain_revisions jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id,domain_commit_id),
            FOREIGN KEY (tenant_id,thread_id,run_id) REFERENCES agent_runs (tenant_id,thread_id,run_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE TABLE agent_domain_inbox (
            tenant_id uuid NOT NULL, product_code text NOT NULL, receipt_id text NOT NULL, payload_sha256 bytea NOT NULL,
            domain_commit_id uuid NOT NULL, PRIMARY KEY (tenant_id,product_code,receipt_id),
            FOREIGN KEY (tenant_id,domain_commit_id) REFERENCES agent_domain_commits(tenant_id,domain_commit_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE TABLE agent_narratives (
            tenant_id uuid NOT NULL, run_id text NOT NULL, message_id text NOT NULL,
            text_sha256 bytea NOT NULL, applied_chars integer NOT NULL DEFAULT 0 CHECK (applied_chars>=0),
            finished boolean NOT NULL DEFAULT false, PRIMARY KEY(tenant_id,run_id),
            FOREIGN KEY(tenant_id,run_id) REFERENCES agent_runs(tenant_id,run_id) ON DELETE CASCADE
        )
    """)
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY durable_tenant ON {table} USING
            (tenant_id = nullif(current_setting('durable.tenant_id', true),'')::uuid) WITH CHECK
            (tenant_id = nullif(current_setting('durable.tenant_id', true),'')::uuid)""")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)

