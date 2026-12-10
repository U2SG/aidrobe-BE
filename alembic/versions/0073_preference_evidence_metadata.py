"""Track evidence metadata without inventing counts for legacy memories.

The durable test fixture builds the current model metadata before replaying
migrations after 0061, so the DDL is intentionally idempotent when these
columns and the named check constraint already exist.
"""

from alembic import op

revision = "0073_preference_evidence_metadata"
down_revision = "0072_designer_task_plan"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Legacy evidence cannot be reconstructed reliably from the memory row
    # alone. Keep these nullable rather than claiming every old row had one
    # observation or treating its first evidence timestamp as the last one.
    op.execute("""
        ALTER TABLE user_preference_memory
        ADD COLUMN IF NOT EXISTS evidence_count integer NULL
    """)
    op.execute("""
        ALTER TABLE user_preference_memory
        ADD COLUMN IF NOT EXISTS last_observed_at timestamptz NULL
    """)
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'ck_user_preference_memory_evidence_count_positive'
                  AND conrelid = 'user_preference_memory'::regclass
            ) THEN
                ALTER TABLE user_preference_memory
                ADD CONSTRAINT ck_user_preference_memory_evidence_count_positive
                CHECK (evidence_count IS NULL OR evidence_count >= 1);
            END IF;
        END;
        $$;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE user_preference_memory
        DROP CONSTRAINT IF EXISTS ck_user_preference_memory_evidence_count_positive
    """)
    op.execute("""
        ALTER TABLE user_preference_memory
        DROP COLUMN IF EXISTS last_observed_at
    """)
    op.execute("""
        ALTER TABLE user_preference_memory
        DROP COLUMN IF EXISTS evidence_count
    """)
