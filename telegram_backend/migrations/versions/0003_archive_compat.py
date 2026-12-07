"""Recognize databases previously migrated with the archived-content feature.

The content archive was removed from the application, but deployments may
already have recorded revision 0003. Keep this revision as a no-op so Alembic
can upgrade those databases without requiring a destructive downgrade.
"""

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
