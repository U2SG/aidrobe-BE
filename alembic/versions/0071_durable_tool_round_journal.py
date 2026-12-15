"""Journal normalized tool-call envelopes and replay receipts for Durable Ask rounds."""

from alembic import op

revision = "0071_durable_tool_round_journal"
down_revision = "0070_ask_execution_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE agent_provider_requests
        ADD COLUMN round_number integer CHECK (round_number IS NULL OR round_number > 0),
        ADD COLUMN assistant_message jsonb,
        ADD COLUMN tool_receipts jsonb NOT NULL DEFAULT '{}'::jsonb,
        ADD COLUMN prompt_tokens integer CHECK (prompt_tokens IS NULL OR prompt_tokens >= 0),
        ADD COLUMN completion_tokens integer CHECK (completion_tokens IS NULL OR completion_tokens >= 0),
        ADD COLUMN round_status text CHECK (
            round_status IS NULL OR round_status IN (
                'tool_calls_pending','tools_completed','final','budget_exhausted'
            )
        ),
        ADD CONSTRAINT ck_agent_provider_tool_round_shape CHECK (
            (operation <> 'tool_round') OR
            (round_number IS NULL AND assistant_message IS NULL AND round_status IS NULL)
            OR
            (round_number IS NOT NULL AND assistant_message IS NOT NULL AND round_status IS NOT NULL)
        ),
        ADD CONSTRAINT ck_agent_provider_tool_round_json CHECK (
            jsonb_typeof(tool_receipts) = 'object'
            AND (assistant_message IS NULL OR jsonb_typeof(assistant_message) = 'object')
            AND (assistant_message IS NULL OR assistant_message->>'role' = 'assistant')
            AND (assistant_message IS NULL OR assistant_message->>'content' = '')
            AND (assistant_message IS NULL OR octet_length(assistant_message::text) <= 16384)
            AND octet_length(tool_receipts::text) <= 8192
        )
    """)
    op.execute("""
        COMMENT ON COLUMN agent_provider_requests.assistant_message IS
        'Normalized tool calls only; content is empty. No provider prose or tool output.'
    """)
    op.execute("""
        COMMENT ON COLUMN agent_provider_requests.tool_receipts IS
        'Per-call status and hash only; never a tool result payload.'
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_agent_provider_tool_round
        ON agent_provider_requests(tenant_id,tool_execution_id,round_number)
        WHERE operation='tool_round' AND assistant_message IS NOT NULL
    """)


def downgrade() -> None:
    op.drop_index("uq_agent_provider_tool_round", table_name="agent_provider_requests")
    op.execute("""
        ALTER TABLE agent_provider_requests
        DROP CONSTRAINT ck_agent_provider_tool_round_json,
        DROP CONSTRAINT ck_agent_provider_tool_round_shape,
        DROP COLUMN round_status,
        DROP COLUMN completion_tokens,
        DROP COLUMN prompt_tokens,
        DROP COLUMN tool_receipts,
        DROP COLUMN assistant_message,
        DROP COLUMN round_number
    """)
