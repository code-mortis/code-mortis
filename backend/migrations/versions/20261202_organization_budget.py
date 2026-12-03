"""Add an optional monthly token cap per organization and the warnings it records."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_organization_budget"
down_revision = "20261202_organization_context"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("organization_settings", sa.Column("monthly_token_cap", sa.BigInteger()))
    op.create_check_constraint("ck_organization_token_cap", "organization_settings",
                               "monthly_token_cap IS NULL OR monthly_token_cap > 0")
    op.create_table(
        "organization_usage_alerts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("threshold", sa.Integer(), nullable=False),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.Column("token_cap", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        # Inbox snapshots only mark warnings read when the inserting transaction is visible to them.
        sa.Column("activity_xid", sa.Text(), nullable=False, server_default=sa.text("pg_current_xact_id()::text")),
        sa.UniqueConstraint("account_id", "month", "threshold", name="uq_organization_usage_alert"),
        sa.CheckConstraint("threshold IN (80, 100)", name="ck_organization_usage_alert_threshold"),
    )


def downgrade():
    op.drop_table("organization_usage_alerts")
    op.drop_constraint("ck_organization_token_cap", "organization_settings", type_="check")
    op.drop_column("organization_settings", "monthly_token_cap")
