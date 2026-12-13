"""Record per-input material revocation without rewriting immutable Run evidence."""

from alembic import op

revision = "0078_ask_material_revocation"
down_revision = "0077_ask_multi_image"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE agent_runs ADD COLUMN material_revoked_at timestamptz
    """)


def downgrade() -> None:
    # An older runtime would otherwise silently allow revoked inputs again.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM agent_runs WHERE material_revoked_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade with revoked material sources';
            END IF;
        END $$;
        ALTER TABLE agent_runs DROP COLUMN material_revoked_at
    """)
