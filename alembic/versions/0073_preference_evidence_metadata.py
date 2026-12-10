"""Track evidence metadata without inventing counts for legacy memories."""

from alembic import op
import sqlalchemy as sa

revision = "0073_preference_evidence_metadata"
down_revision = "0072_designer_task_plan"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Legacy evidence cannot be reconstructed reliably from the memory row
    # alone. Keep these nullable rather than claiming every old row had one
    # observation or treating its first evidence timestamp as the last one.
    op.add_column(
        "user_preference_memory",
        sa.Column("evidence_count", sa.Integer(), nullable=True),
    )
    op.add_column(
        "user_preference_memory",
        sa.Column("last_observed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "evidence_count_positive",
        "user_preference_memory",
        "evidence_count IS NULL OR evidence_count >= 1",
    )


def downgrade() -> None:
    op.drop_constraint("evidence_count_positive", "user_preference_memory", type_="check")
    op.drop_column("user_preference_memory", "last_observed_at")
    op.drop_column("user_preference_memory", "evidence_count")
