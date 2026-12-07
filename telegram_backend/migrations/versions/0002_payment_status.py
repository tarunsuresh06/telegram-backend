"""Store the buyer's payment message and when review starts."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS status_message_id BIGINT")
    op.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS review_started_at TEXT")


def downgrade() -> None:
    op.drop_column("purchases", "review_started_at")
    op.drop_column("purchases", "status_message_id")
