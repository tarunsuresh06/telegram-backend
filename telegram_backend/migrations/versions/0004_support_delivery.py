"""Add durable delivery state for support replies and closure notices."""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE support_delivery_jobs (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            ticket_id INTEGER NOT NULL REFERENCES tickets(id),
            message_id INTEGER UNIQUE REFERENCES ticket_messages(id),
            notice TEXT,
            state TEXT NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued', 'claimed', 'sending', 'delivered', 'failed', 'ambiguous')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 5),
            available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            lease_token UUID,
            lease_until TIMESTAMPTZ,
            last_error TEXT,
            CHECK ((message_id IS NULL) <> (notice IS NULL))
        )
    """)
    op.execute("CREATE UNIQUE INDEX support_delivery_one_notice ON support_delivery_jobs (ticket_id) WHERE message_id IS NULL")
    op.execute("CREATE INDEX support_delivery_ready ON support_delivery_jobs (available_at, id) WHERE state = 'queued'")
    op.execute("CREATE INDEX support_delivery_lease ON support_delivery_jobs (lease_until) WHERE state IN ('claimed', 'sending')")
    op.execute("""
        INSERT INTO support_delivery_jobs (ticket_id, message_id)
        SELECT ticket_id, id FROM ticket_messages WHERE sender = 'staff' AND delivered_at IS NULL
        ORDER BY id
    """)
    op.execute("""
        INSERT INTO support_delivery_jobs (ticket_id, notice)
        SELECT id, pending_notice FROM tickets WHERE pending_notice IS NOT NULL ORDER BY id
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM support_delivery_jobs) THEN
                RAISE EXCEPTION 'Support delivery history exists. Keep revision 0004 and use a compatible application build.';
            END IF;
        END $$
    """)
    op.drop_table("support_delivery_jobs")
