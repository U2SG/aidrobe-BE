"""Persist provider request identities and retrievable response references."""

from alembic import op

revision = "0069_provider_request_ledger"
down_revision = "0068_durable_tool_calls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_provider_requests (
            tenant_id uuid NOT NULL,
            request_attempt_id uuid NOT NULL,
            run_id text NOT NULL,
            tool_execution_id uuid NOT NULL,
            provider text NOT NULL CHECK (provider IN ('openai','qwen')),
            model text NOT NULL,
            operation text NOT NULL CHECK (operation IN ('ask','tool_round','polish_reason','retrieve')),
            status text NOT NULL CHECK (status IN
                ('dispatching','response_received','failed','retrieved','consumed','unavailable')),
            client_request_id text,
            provider_request_id text,
            response_id text,
            response_model text,
            stored boolean NOT NULL DEFAULT false,
            http_status integer,
            tokens_used integer NOT NULL DEFAULT 0 CHECK (tokens_used >= 0),
            error_type text,
            created_at timestamptz NOT NULL DEFAULT now(),
            response_received_at timestamptz,
            retrieved_at timestamptz,
            PRIMARY KEY (tenant_id,request_attempt_id),
            FOREIGN KEY (tenant_id,run_id) REFERENCES agent_runs(tenant_id,run_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        CREATE INDEX idx_agent_provider_requests_run
        ON agent_provider_requests(tenant_id,run_id,created_at DESC)
    """)
    op.execute("""
        CREATE INDEX idx_agent_provider_requests_execution
        ON agent_provider_requests(tenant_id,tool_execution_id,operation,created_at DESC)
    """)
    op.execute("""
        CREATE INDEX idx_agent_provider_requests_response
        ON agent_provider_requests(tenant_id,provider,response_id)
        WHERE response_id IS NOT NULL
    """)
    op.execute("ALTER TABLE agent_provider_requests ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY durable_tenant ON agent_provider_requests USING
            (tenant_id = nullif(current_setting('durable.tenant_id', true),'')::uuid) WITH CHECK
            (tenant_id = nullif(current_setting('durable.tenant_id', true),'')::uuid)
    """)


def downgrade() -> None:
    op.drop_table("agent_provider_requests")
