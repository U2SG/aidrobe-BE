"""Independently checkpoint each distinct reference image of an Ask Run."""

from alembic import op

revision = "0077_ask_multi_image"
down_revision = "0076_ask_material_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DROP INDEX uq_agent_provider_material_vision;
        CREATE UNIQUE INDEX uq_agent_provider_material_vision
        ON agent_provider_requests(tenant_id,tool_execution_id,material_sha256)
        WHERE operation='material_vision'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM agent_provider_requests WHERE operation='material_vision'
                GROUP BY tenant_id,tool_execution_id HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade with multi-image vision receipts';
            END IF;
        END $$;
        DROP INDEX uq_agent_provider_material_vision;
        CREATE UNIQUE INDEX uq_agent_provider_material_vision
        ON agent_provider_requests(tenant_id,tool_execution_id)
        WHERE operation='material_vision'
    """)
