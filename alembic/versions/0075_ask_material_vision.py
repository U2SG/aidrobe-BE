"""Checkpoint a current-turn visual observation in the existing provider journal."""

from alembic import op

revision = "0075_ask_material_vision"
down_revision = "0074_memory_correction_semantics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE agent_provider_requests
        DROP CONSTRAINT agent_provider_requests_operation_check,
        ADD CONSTRAINT agent_provider_requests_operation_check CHECK (
            operation IN ('ask','tool_round','polish_reason','retrieve','material_vision')
        ),
        ADD COLUMN material_sha256 bytea,
        ADD COLUMN material_observation jsonb,
        ADD COLUMN material_observation_sha256 bytea,
        ADD CONSTRAINT ck_agent_provider_material_vision CHECK (
            (operation <> 'material_vision' AND material_sha256 IS NULL
                AND material_observation IS NULL AND material_observation_sha256 IS NULL)
            OR (operation = 'material_vision' AND material_sha256 IS NOT NULL
                AND octet_length(material_sha256) = 32
                AND (
                    (status IN ('dispatching','failed') AND material_observation IS NULL
                        AND material_observation_sha256 IS NULL)
                    OR (status IN ('response_received','consumed') AND material_observation IS NOT NULL
                        AND jsonb_typeof(material_observation) = 'object'
                        AND octet_length(material_observation::text) <= 8192
                        AND material_observation_sha256 IS NOT NULL
                        AND octet_length(material_observation_sha256) = 32)
                ))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_agent_provider_material_vision
        ON agent_provider_requests(tenant_id,tool_execution_id)
        WHERE operation='material_vision'
    """)


def downgrade() -> None:
    # Refuse a destructive rollback after image requests have been admitted.
    # The existing ledger is execution evidence and must not be reclassified.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM agent_provider_requests WHERE operation='material_vision') THEN
                RAISE EXCEPTION 'Cannot downgrade with retained material vision receipts';
            END IF;
        END $$;
    """)
    op.execute("""
        DROP INDEX uq_agent_provider_material_vision;
        ALTER TABLE agent_provider_requests
        DROP CONSTRAINT ck_agent_provider_material_vision,
        DROP COLUMN material_observation_sha256,
        DROP COLUMN material_observation,
        DROP COLUMN material_sha256,
        DROP CONSTRAINT agent_provider_requests_operation_check,
        ADD CONSTRAINT agent_provider_requests_operation_check CHECK (
            operation IN ('ask','tool_round','polish_reason','retrieve')
        )
    """)
