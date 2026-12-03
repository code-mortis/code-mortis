"""Add organization exclusions and background context that add to each repository's own values."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_organization_context"
down_revision = "20261202_organization_settings"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("organization_settings", sa.Column("exclusions", sa.Text(), nullable=False, server_default=""))
    op.add_column("organization_settings", sa.Column("background", sa.Text(), nullable=False, server_default=""))
    # Each repository keeps a copy of its organization's context so every policy reader stays a pure function.
    op.add_column("repositories", sa.Column("organization_context", sa.JSON(), nullable=False,
                                            server_default=sa.text("'{}'::json")))


def downgrade():
    op.drop_column("repositories", "organization_context")
    op.drop_column("organization_settings", "background")
    op.drop_column("organization_settings", "exclusions")
