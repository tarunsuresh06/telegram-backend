"""Transactional support notification delivery."""

from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from telegram_backend.shop import ShopStore


class DeliveryStore(ShopStore):
    def recover(self, conn):
        conn.execute(text("""
            UPDATE support_delivery_jobs
            SET state = CASE WHEN state = 'sending' THEN 'ambiguous'
                             WHEN attempts = 5 THEN 'failed' ELSE 'queued' END,
                last_error = CASE WHEN state = 'sending' THEN 'send_lease_expired' ELSE 'claim_lease_expired' END,
                lease_until = NULL
            WHERE state IN ('claimed', 'sending') AND lease_until <= now()
        """))

    def claim(self):
        with self.write() as conn:
            self.recover(conn)
            row = conn.execute(text("""
                WITH next_job AS (
                    SELECT id FROM support_delivery_jobs
                    WHERE state = 'queued' AND available_at <= now()
                    ORDER BY available_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE support_delivery_jobs j
                SET state = 'claimed', attempts = attempts + 1, lease_token = :token,
                    lease_until = now() + interval '60 seconds'
                FROM next_job, tickets t
                WHERE j.id = next_job.id AND t.id = j.ticket_id
                RETURNING j.id, j.ticket_id AS "ticketId", t.user_id AS "userId", j.notice,
                          (SELECT message FROM ticket_messages WHERE id = j.message_id) AS reply,
                          j.lease_token AS "leaseToken"
            """), {"token": uuid4()}).mappings().first()
            return dict(row) if row else None

    def start_delivery(self, job_id, token):
        with self.write() as conn:
            result = conn.execute(text("""
                UPDATE support_delivery_jobs SET state = 'sending', lease_until = now() + interval '60 seconds'
                WHERE id = :id AND lease_token = :token AND state = 'claimed' AND lease_until > now()
            """), {"id": job_id, "token": token})
            if result.rowcount != 1:
                raise HTTPException(409, "Delivery lease is no longer active.")

    def acknowledge(self, job_id, token):
        with self.write() as conn:
            row = conn.execute(text("""
                UPDATE support_delivery_jobs SET state = 'delivered', lease_until = NULL, last_error = NULL
                WHERE id = :id AND lease_token = :token AND state IN ('sending', 'ambiguous', 'delivered')
                RETURNING ticket_id, message_id, notice
            """), {"id": job_id, "token": token}).mappings().first()
            if row is None:
                raise HTTPException(409, "Delivery lease does not match.")
            if row["message_id"] is not None:
                conn.execute(text("""
                    UPDATE ticket_messages SET delivered_at = COALESCE(delivered_at, :now) WHERE id = :id
                """), {"id": row["message_id"], "now": now_iso()})
            else:
                conn.execute(text("""
                    UPDATE tickets SET pending_notice = NULL WHERE id = :id AND pending_notice = :notice
                """), {"id": row["ticket_id"], "notice": row["notice"]})

    def fail_delivery(self, job_id, token, outcome, retry_after):
        with self.write() as conn:
            result = conn.execute(text("""
                UPDATE support_delivery_jobs
                SET state = CASE WHEN :outcome = 'ambiguous' THEN 'ambiguous'
                                 WHEN :outcome = 'retry' AND attempts < 5 THEN 'queued' ELSE 'failed' END,
                    last_error = :outcome, lease_until = NULL,
                    available_at = now() + greatest(:retry, 10 * attempts) * interval '1 second'
                WHERE id = :id AND lease_token = :token AND state = 'sending'
            """), {"id": job_id, "token": token, "outcome": outcome, "retry": retry_after})
            if result.rowcount != 1:
                raise HTTPException(409, "Delivery lease does not match.")


def now_iso():
    return datetime.now(UTC).isoformat()
