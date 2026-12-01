"""Store repository chat settings independently of review and scan limits."""

import sqlalchemy as sa
from alembic import op

revision = "20261128_chat_settings"
down_revision = "20261128_repository_chat"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("repositories", sa.Column("chat_settings", sa.JSON(), nullable=False,
                                           server_default=sa.text("'{}'::json")))


def downgrade():
    op.drop_column("repositories", "chat_settings")
