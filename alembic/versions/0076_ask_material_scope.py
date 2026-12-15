"""Conversation-scoped references to existing private Run input and vision receipts."""

from alembic import op

revision = "0076_ask_material_scope"
down_revision = "0075_ask_material_vision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE agent_thread_domains
        ADD COLUMN material_source_run_id text,
        ADD COLUMN material_input_run_id text,
        ADD CONSTRAINT ck_agent_thread_material_source CHECK (
            (material_source_run_id IS NULL) = (material_input_run_id IS NULL)
            AND (material_source_run_id IS NULL OR (
                octet_length(material_source_run_id) BETWEEN 1 AND 512
                AND octet_length(material_input_run_id) BETWEEN 1 AND 512
            ))
        )
    """)
    # Only references are stored here. Resolution always joins the owning
    # conversation, retained input, confirmed commit and consumed receipt.
    # Erasing a conversation/Thread cascades this existing binding.


def downgrade() -> None:
    op.execute("""
        ALTER TABLE agent_thread_domains
        DROP CONSTRAINT ck_agent_thread_material_source,
        DROP COLUMN material_input_run_id,
        DROP COLUMN material_source_run_id
    """)
