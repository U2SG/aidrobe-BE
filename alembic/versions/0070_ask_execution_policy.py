"""Persist the selected provider and resource budget on each Durable Ask effect."""

from alembic import op

revision = "0070_ask_execution_policy"
down_revision = "0069_provider_request_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE agent_tool_executions ADD COLUMN execution_policy jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE agent_tool_executions DROP COLUMN execution_policy")
