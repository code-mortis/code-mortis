"""Add organization defaults that new repositories copy when they are first synchronized."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_organization_settings"
down_revision = "20261202_organization_rules"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "organization_settings",
        sa.Column("account_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("connection_id", sa.String(36), sa.ForeignKey("connections.id")),
        sa.Column("review", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("scan", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("chat", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    op.drop_table("organization_settings")
