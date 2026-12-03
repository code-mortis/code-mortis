"""Add organization-scoped custom review rules keyed by GitHub account."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_organization_rules"
down_revision = "20261130_chat_changes"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("review_rules", sa.Column("account_id", sa.BigInteger()))
    op.drop_constraint("ck_review_rule_scope", "review_rules", type_="check")
    op.create_check_constraint(
        "ck_review_rule_scope", "review_rules",
        "(scope = 'repository' AND repository_id IS NOT NULL AND account_id IS NULL) OR "
        "(scope = 'organization' AND repository_id IS NULL AND account_id IS NOT NULL) OR "
        "(scope = 'workspace' AND repository_id IS NULL AND account_id IS NULL)",
    )
    op.create_index("uq_review_rule_organization_position", "review_rules", ["account_id", "position"],
                    unique=True, postgresql_where=sa.text("scope = 'organization'"))


def downgrade():
    op.execute("DELETE FROM review_rules WHERE scope = 'organization'")
    op.drop_index("uq_review_rule_organization_position", table_name="review_rules")
    op.drop_constraint("ck_review_rule_scope", "review_rules", type_="check")
    op.create_check_constraint(
        "ck_review_rule_scope", "review_rules",
        "(scope = 'repository' AND repository_id IS NOT NULL) OR (scope = 'workspace' AND repository_id IS NULL)",
    )
    op.drop_column("review_rules", "account_id")
