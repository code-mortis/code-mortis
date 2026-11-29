"""Save private repository conversations and their generated artifacts."""

import sqlalchemy as sa
from alembic import op

revision = "20261128_repository_chat"
down_revision = "20261128_security_scan_status"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("repository_chats",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("repository_id", sa.BigInteger(), sa.ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("commit_sha", sa.String(40), nullable=False),
        sa.Column("graph_enabled", sa.Boolean(), nullable=False),
        sa.Column("policy_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_repository_chats_owner", "repository_chats", ["repository_id", "actor_id", "created_at"])
    op.create_table("repository_chat_turns",
        sa.Column("job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("chat_id", sa.String(36), sa.ForeignKey("repository_chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_id", sa.String(36), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("output", sa.String(10), nullable=False),
        sa.Column("answer", sa.JSON(), nullable=True),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("chat_id", "request_id"))


def downgrade():
    op.drop_table("repository_chat_turns")
    op.drop_table("repository_chats")
