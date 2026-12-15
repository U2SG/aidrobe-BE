"""Bind client tool receipts to a single subsequent Run."""
from alembic import op

revision = "0064_durable_frontend"
down_revision = "0063_durable_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_frontend_calls (
            tenant_id UUID NOT NULL, thread_id TEXT NOT NULL, run_id TEXT NOT NULL,
            tool_call_id TEXT NOT NULL, tool_name TEXT NOT NULL,
            consumed_by TEXT, result_digest CHAR(64),
            PRIMARY KEY (tenant_id, thread_id, tool_call_id),
            FOREIGN KEY (tenant_id, thread_id, run_id) REFERENCES agent_runs(tenant_id, thread_id, run_id) ON DELETE CASCADE,
            FOREIGN KEY (tenant_id, thread_id, consumed_by) REFERENCES agent_runs(tenant_id, thread_id, run_id) ON DELETE CASCADE,
            CHECK ((consumed_by IS NULL) = (result_digest IS NULL))
        )
    """)
    op.execute("ALTER TABLE agent_frontend_calls ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY frontend_tenant ON agent_frontend_calls
        USING (tenant_id = nullif(current_setting('durable.tenant_id', true), '')::uuid)
    """)


    op.execute("""
        CREATE TABLE agent_archive_erasures (
            tenant_id UUID NOT NULL, object_key TEXT NOT NULL, object_version TEXT NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id,object_key,object_version)
        )
    """)
    op.execute("ALTER TABLE agent_archive_erasures ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY erase_tenant ON agent_archive_erasures
        USING (tenant_id = nullif(current_setting('durable.tenant_id', true), '')::uuid)
    """)


def downgrade() -> None:
    op.drop_table("agent_archive_erasures")
    op.drop_table("agent_frontend_calls")
