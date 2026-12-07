"""Manual reviewer decisions and fenced Telegram invite attempts."""

from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from telegram_backend.checkout import CheckoutStore, bundle_row, now_iso, one, plan_row


def blocked(row):
    if row is None:
        return "not_found"
    return {
        "approved": "already_handled", "rejected": "already_handled", "approving": "in_progress",
    }.get(row["status"], "not_reviewable")


class PaymentStore(CheckoutStore):
    def payment_bundle(self, purchase_id):
        with self.engine.connect() as conn:
            return bundle_row(conn, one(conn, "SELECT * FROM purchases WHERE id = :id", id=purchase_id))

    def pending_reviews(self, limit):
        with self.engine.connect() as conn:
            total = conn.scalar(text("SELECT count(*) FROM purchases WHERE status = 'payment_pending'"))
            rows = conn.execute(text("""
                SELECT * FROM purchases WHERE status = 'payment_pending' ORDER BY created_at, id LIMIT :limit
            """), {"limit": limit}).mappings().all()
            interrupted = conn.scalar(text("SELECT count(*) FROM purchases WHERE status = 'approving'"))
            return {"total": total, "rows": [bundle_row(conn, row) for row in rows], "approving": interrupted}

    def admin_messages(self, purchase_id):
        return [[row["chat_id"], row["message_id"]] for row in self.rows("""
            SELECT chat_id, message_id FROM admin_messages WHERE purchase_id = :id ORDER BY id
        """, id=purchase_id)]

    def decide(self, purchase_id, reviewer, action):
        with self.write() as conn:
            row = one(conn, "SELECT * FROM purchases WHERE id = :id FOR UPDATE", id=purchase_id)
            if row is None or row["status"] != "payment_pending":
                return blocked(row)
            if action == "review":
                if row["review_started_at"] is not None:
                    return "review_started"
                conn.execute(text("UPDATE purchases SET review_started_at = :now, updated_at = :now WHERE id = :id"),
                             {"id": purchase_id, "now": now_iso()})
                return "started"
            conn.execute(text("""
                UPDATE purchases SET status = 'rejected', reviewed_by = :reviewer, reviewed_at = :now,
                    screenshot_target = 0, updated_at = :now WHERE id = :id
            """), {"id": purchase_id, "reviewer": reviewer, "now": now_iso()})
            return "rejected"

    def claim_approval(self, purchase_id, reviewer):
        with self.write() as conn:
            purchase = one(conn, "SELECT * FROM purchases WHERE id = :id FOR UPDATE", id=purchase_id)
            if purchase is None:
                return {"kind": "not_found"}
            if purchase["status"] == "approved":
                return {"kind": "approved", **bundle_row(conn, purchase)}
            if purchase["status"] == "approving":
                attempt = one(conn, """
                    SELECT state, lease_until <= now() AS expired FROM payment_approval_attempts WHERE purchase_id = :id
                """, id=purchase_id)
                if attempt is None or attempt["state"] == "ambiguous":
                    return {"kind": "ambiguous"}
                if not attempt["expired"]:
                    return {"kind": "in_progress"}
                if attempt["state"] != "claimed":
                    conn.execute(text("""
                        UPDATE payment_approval_attempts SET state = 'ambiguous', updated_at = now()
                        WHERE purchase_id = :id AND state = 'sending'
                    """), {"id": purchase_id})
                    return {"kind": "ambiguous"}
                # The old token never entered the sending state. Fence it with a new token.
                conn.execute(text("UPDATE payment_approval_attempts SET state = 'failed', updated_at = now() WHERE purchase_id = :id"),
                             {"id": purchase_id})
                purchase = one(conn, """
                    UPDATE purchases SET status = 'payment_pending', updated_at = :now WHERE id = :id RETURNING *
                """, id=purchase_id, now=now_iso())
            if purchase["status"] != "payment_pending":
                return {"kind": blocked(purchase)}
            plan = plan_row(conn, purchase["plan_id"], lock=True)
            if plan is None or not plan["is_active"]:
                return {"kind": "plan_unavailable"}
            if plan["group_chat_id"] is None:
                return {"kind": "no_group"}
            attempt_id = uuid4()
            conn.execute(text("""
                INSERT INTO payment_approval_attempts (purchase_id, attempt_id, reviewer_id, group_chat_id, state, lease_until)
                VALUES (:id, :attempt, :reviewer, :group, 'claimed', now() + interval '60 seconds')
                ON CONFLICT (purchase_id) DO UPDATE SET attempt_id = excluded.attempt_id,
                    reviewer_id = excluded.reviewer_id, group_chat_id = excluded.group_chat_id,
                    state = excluded.state, lease_until = excluded.lease_until, updated_at = now()
            """), {"id": purchase_id, "attempt": attempt_id, "reviewer": reviewer, "group": plan["group_chat_id"]})
            changed = one(conn, """
                UPDATE purchases SET status = 'approving', updated_at = :now WHERE id = :id RETURNING *
            """, id=purchase_id, now=now_iso())
            return {"kind": "started", "attemptId": attempt_id, "groupChatId": plan["group_chat_id"],
                    **bundle_row(conn, changed)}

    def approval_attempt(self, purchase_id, reviewer):
        rows = self.rows("""
            SELECT attempt_id AS "attemptId", group_chat_id AS "groupChatId",
                   CASE WHEN state = 'sending' AND lease_until <= now() THEN 'ambiguous' ELSE state END AS state
            FROM payment_approval_attempts WHERE purchase_id = :id AND reviewer_id = :reviewer
        """, id=purchase_id, reviewer=reviewer)
        return dict(rows[0]) if rows else None

    def start_invite(self, purchase_id, reviewer, attempt_id):
        with self.write() as conn:
            purchase, attempt = self._locked_attempt(conn, purchase_id, reviewer, attempt_id)
            if purchase["status"] != "approving" or attempt["state"] != "claimed" or attempt["expired"]:
                raise HTTPException(409, "The approval lease is no longer active.")
            plan = plan_row(conn, purchase["plan_id"], lock=True)
            if not plan or not plan["is_active"] or plan["group_chat_id"] != attempt["group_chat_id"]:
                self._return_to_review(conn, purchase_id)
                return False
            conn.execute(text("""
                UPDATE payment_approval_attempts SET state = 'sending', lease_until = now() + interval '60 seconds',
                    updated_at = now() WHERE purchase_id = :id
            """), {"id": purchase_id})
            return True

    def fail_invite(self, purchase_id, reviewer, attempt_id, definitive):
        with self.write() as conn:
            purchase, attempt = self._locked_attempt(conn, purchase_id, reviewer, attempt_id)
            if purchase["status"] != "approving" or attempt["state"] not in {"sending", "ambiguous"}:
                raise HTTPException(409, "The attempt is no longer sending.")
            if definitive:
                self._return_to_review(conn, purchase_id)
            else:
                conn.execute(text("""
                    UPDATE payment_approval_attempts SET state = 'ambiguous', updated_at = now() WHERE purchase_id = :id
                """), {"id": purchase_id})

    def complete_invite(self, purchase_id, reviewer, attempt_id, link, expires):
        with self.write() as conn:
            purchase, attempt = self._locked_attempt(conn, purchase_id, reviewer, attempt_id)
            if attempt["state"] == "completed" and purchase["status"] == "approved":
                return bundle_row(conn, purchase)
            if purchase["status"] != "approving" or attempt["state"] not in {"sending", "ambiguous"}:
                raise HTTPException(409, "The attempt cannot be completed.")
            changed = one(conn, """
                UPDATE purchases SET status = 'approved', invite_link = :link, invite_expires_at = :expires,
                    reviewed_by = :reviewer, reviewed_at = :now, screenshot_target = 0, updated_at = :now
                WHERE id = :id RETURNING *
            """, id=purchase_id, link=link, expires=expires, reviewer=reviewer, now=now_iso())
            conn.execute(text("""
                UPDATE payment_approval_attempts SET state = 'completed', updated_at = now() WHERE purchase_id = :id
            """), {"id": purchase_id})
            # The attempt's group, rather than a subsequently edited plan, owns this link.
            conn.execute(text("""
                UPDATE groups SET last_invite_link = :link, last_invite_expires_at = :expires, updated_at = :now
                WHERE chat_id = :group
            """), {"link": link, "expires": expires, "now": now_iso(), "group": attempt["group_chat_id"]})
            return bundle_row(conn, changed)

    @staticmethod
    def _locked_attempt(conn, purchase_id, reviewer, attempt_id):
        purchase = one(conn, "SELECT * FROM purchases WHERE id = :id FOR UPDATE", id=purchase_id)
        attempt = one(conn, """
            SELECT *, lease_until <= now() AS expired FROM payment_approval_attempts
            WHERE purchase_id = :id AND reviewer_id = :reviewer AND attempt_id = :attempt
        """, id=purchase_id, reviewer=reviewer, attempt=attempt_id)
        if purchase is None or attempt is None:
            raise HTTPException(409, "The approval attempt does not match.")
        return purchase, attempt

    @staticmethod
    def _return_to_review(conn, purchase_id):
        conn.execute(text("UPDATE payment_approval_attempts SET state = 'failed', updated_at = now() WHERE purchase_id = :id"),
                     {"id": purchase_id})
        conn.execute(text("UPDATE purchases SET status = 'payment_pending', updated_at = :now WHERE id = :id"),
                     {"id": purchase_id, "now": now_iso()})
