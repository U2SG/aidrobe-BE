"""Bind a trusted source commit to its current Temporal delivery Run."""

from alembic import op

revision = "0066_durable_domain_sync"
down_revision = "0065_observed_product_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_domain_sync_runs (
            tenant_id uuid NOT NULL, thread_id text NOT NULL, domain_commit_id uuid NOT NULL, run_id text NOT NULL,
            PRIMARY KEY (tenant_id,domain_commit_id), UNIQUE (tenant_id,run_id),
            FOREIGN KEY (tenant_id,thread_id,run_id) REFERENCES agent_runs(tenant_id,thread_id,run_id)
                ON DELETE CASCADE,
            FOREIGN KEY (tenant_id,domain_commit_id) REFERENCES agent_domain_commits(tenant_id,domain_commit_id)
                ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
        )
    """)
    op.execute("ALTER TABLE agent_domain_sync_runs ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY durable_tenant ON agent_domain_sync_runs
        USING (tenant_id=nullif(current_setting('durable.tenant_id',true),'')::uuid)
    """)


def downgrade() -> None:
    op.drop_table("agent_domain_sync_runs")
