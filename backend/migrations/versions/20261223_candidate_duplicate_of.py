"""Mark a review candidate that was merged into another finding of the same review."""

from alembic import op

revision = "20261223_candidate_duplicate_of"
down_revision = "20261202_attempt_started_index"
branch_labels = None
depends_on = None


def upgrade():
    # An upgrade that passes 20261127_unified_mcp already has the column.
    op.execute("ALTER TABLE review_candidates ADD COLUMN IF NOT EXISTS duplicate_of VARCHAR(36)")


def downgrade():
    op.drop_column("review_candidates", "duplicate_of")
