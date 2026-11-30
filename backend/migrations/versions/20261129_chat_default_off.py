"""Keep repository chat off for repositories that existed before the chat release."""

import sqlalchemy as sa
from alembic import op

revision = "20261129_chat_default_off"
down_revision = "20261128_chat_settings"
branch_labels = None
depends_on = None


def upgrade():
    # Repositories added after this revision keep the enabled default from an empty object.
    op.execute(sa.text("""UPDATE repositories SET chat_settings = '{"enabled": false}'::json
                          WHERE chat_settings::jsonb = '{}'::jsonb"""))


def downgrade():
    # An administrator may have enabled chat since the upgrade; keep the saved choice.
    pass
