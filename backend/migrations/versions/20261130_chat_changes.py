"""Let a repository chat focus on the changes in a pull request or branch."""

import sqlalchemy as sa
from alembic import op

revision = "20261130_chat_changes"
down_revision = "20261129_chat_default_off"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("repository_chats", sa.Column("pr_id", sa.String(36), sa.ForeignKey("pull_requests.id", ondelete="SET NULL"), nullable=True))
    op.add_column("repository_chats", sa.Column("pull_number", sa.Integer(), nullable=True))
    op.add_column("repository_chats", sa.Column("branch", sa.Text(), nullable=True))
    op.add_column("repository_chats", sa.Column("base_sha", sa.String(40), nullable=True))


def downgrade():
    for column in ("base_sha", "branch", "pull_number", "pr_id"):
        op.drop_column("repository_chats", column)
