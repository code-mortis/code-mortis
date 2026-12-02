"""Index engine attempts by start time for monthly organization usage."""

from alembic import op

revision = "20261202_attempt_started_index"
down_revision = "20261202_organization_budget"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_analysis_attempts_started_at", "analysis_attempts", ["started_at"])


def downgrade():
    op.drop_index("ix_analysis_attempts_started_at", table_name="analysis_attempts")
