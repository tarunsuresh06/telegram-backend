"""Persist the latest fenced Telegram invite attempt for each purchase."""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE payment_approval_attempts (
            purchase_id INTEGER PRIMARY KEY REFERENCES purchases(id),
            attempt_id UUID NOT NULL UNIQUE,
            reviewer_id BIGINT NOT NULL,
            group_chat_id BIGINT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('claimed','sending','ambiguous','failed','completed')),
            lease_until TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Payment approval attempts must be retained.")
