"""Keep the original outfit-plan identity and version for create-only compensation."""

from alembic import op

revision = "0067_durable_plan_receipts"
down_revision = "0066_durable_domain_sync"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_outfit_plan_receipts (
            tenant_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            tool_execution_id uuid NOT NULL,
            rejected boolean NOT NULL DEFAULT false,
            plan_id uuid UNIQUE, outfit_id uuid, planned_date date,
            plan_updated_at timestamptz, plan_xmin text,
            compensated_at timestamptz,
            CHECK ((rejected AND plan_id IS NULL AND outfit_id IS NULL AND planned_date IS NULL
                    AND plan_updated_at IS NULL AND plan_xmin IS NULL AND compensated_at IS NULL)
               OR (NOT rejected AND plan_id IS NOT NULL AND outfit_id IS NOT NULL AND planned_date IS NOT NULL
                    AND plan_updated_at IS NOT NULL AND plan_xmin IS NOT NULL)),
            PRIMARY KEY (tenant_id,tool_execution_id),
            FOREIGN KEY (tenant_id,tool_execution_id) REFERENCES agent_tool_executions
                (tenant_id,tool_execution_id) ON DELETE CASCADE
        )
    """)
    # Retain evidence if the plan/outfit disappears so query cannot mistake a
    # later deletion for proof that an earlier creation never happened.
    op.execute("ALTER TABLE agent_outfit_plan_receipts ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY durable_tenant ON agent_outfit_plan_receipts
        USING (tenant_id=nullif(current_setting('durable.tenant_id',true),'')::uuid)
    """)


def downgrade() -> None:
    op.drop_table("agent_outfit_plan_receipts")
