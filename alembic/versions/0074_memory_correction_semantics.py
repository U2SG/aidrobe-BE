"""Persist the semantic difference between deletion and user correction.

Revision ID: 0074_memory_correction_semantics
Revises: 0073_preference_evidence_metadata
"""
from alembic import op

revision = "0074_memory_correction_semantics"
down_revision = "0073_preference_evidence_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE user_preference_memory
        ADD COLUMN IF NOT EXISTS deletion_reason varchar(24) NULL
    """)
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'ck_user_preference_memory_deletion_reason_enum'
                  AND conrelid = 'user_preference_memory'::regclass
            ) THEN
                ALTER TABLE user_preference_memory
                ADD CONSTRAINT ck_user_preference_memory_deletion_reason_enum
                CHECK (
                    deletion_reason IS NULL OR
                    deletion_reason IN ('deleted', 'marked_wrong', 'cleared', 'forgotten')
                );
            END IF;
        END;
        $$;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE user_preference_memory
        DROP CONSTRAINT IF EXISTS ck_user_preference_memory_deletion_reason_enum
    """)
    op.execute("""
        ALTER TABLE user_preference_memory
        DROP COLUMN IF EXISTS deletion_reason
    """)
