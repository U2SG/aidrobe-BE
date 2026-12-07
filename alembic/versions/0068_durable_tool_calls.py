"""Bind every admitted tool call to its effect, including cross-run idempotent replays."""

from alembic import op

revision = "0068_durable_tool_calls"
down_revision = "0067_durable_plan_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_tool_calls (
            tenant_id uuid NOT NULL, run_id text NOT NULL, tool_call_id text NOT NULL,
            tool_execution_id uuid NOT NULL,
            PRIMARY KEY (tenant_id,run_id,tool_call_id),
            FOREIGN KEY (tenant_id,run_id) REFERENCES agent_runs(tenant_id,run_id) ON DELETE CASCADE,
            FOREIGN KEY (tenant_id,tool_execution_id)
                REFERENCES agent_tool_executions(tenant_id,tool_execution_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        INSERT INTO agent_tool_calls(tenant_id,run_id,tool_call_id,tool_execution_id)
        SELECT tenant_id,run_id,tool_call_id,tool_execution_id FROM agent_tool_executions
    """)
    op.execute("CREATE INDEX ix_agent_tool_calls_effect ON agent_tool_calls(tenant_id,tool_execution_id)")
    op.execute("ALTER TABLE agent_tool_calls ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY durable_tenant ON agent_tool_calls
        USING (tenant_id=nullif(current_setting('durable.tenant_id',true),'')::uuid)
    """)


def downgrade() -> None:
    op.drop_table("agent_tool_calls")
