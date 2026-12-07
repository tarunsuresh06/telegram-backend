"""Checkout and purchase queries on the shared backend pool."""

import random
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import text

from telegram_backend.media import UPI_COLUMNS, lock_upi
from telegram_backend.reads import PLAN_COLUMNS
from telegram_backend.shop import ShopStore
from telegram_backend.support import public_row

ACTIVE = "'plan_selected', 'payment_pending', 'approving', 'approved'"


def one(conn, sql, **params):
    return conn.execute(text(sql), params).mappings().first()


def now_iso():
    return datetime.now(UTC).isoformat()


def plan_row(conn, plan_id, *, lock=False):
    clause = " FOR SHARE" if lock else ""
    return one(conn, f"SELECT {PLAN_COLUMNS} FROM plans WHERE id = :id{clause}", id=plan_id)


def bundle_row(conn, purchase):
    if purchase is None:
        return None
    plan = plan_row(conn, purchase["plan_id"])
    buyer = one(conn, """
        SELECT telegram_id, username, first_name, last_name FROM users WHERE telegram_id = :id
    """, id=purchase["user_id"])
    upi = one(conn, "SELECT upi_id FROM upi_accounts WHERE id = :id", id=purchase["upi_account_id"])
    return {"purchase": public_row(purchase), "plan": public_row(plan), "buyer": public_row(buyer),
            "upiId": upi["upi_id"] if upi else None}


def purchase_result(kind, purchase=None, plan=None, account=None):
    return {"kind": kind, "purchase": public_row(purchase), "plan": public_row(plan), "account": public_row(account)}


def clear_target(conn, user_id):
    conn.execute(text("UPDATE purchases SET screenshot_target = 0 WHERE user_id = :user AND screenshot_target = 1"),
                 {"user": user_id})


def assigned_account(conn, purchase, moment):
    cutoff = (moment - timedelta(hours=24)).isoformat()
    rows = list(conn.execute(text(f"""
        SELECT {UPI_COLUMNS} FROM upi_accounts a
        WHERE a.is_active = 1 AND (a.daily_payment_limit IS NULL OR (
            SELECT count(*) FROM purchases p WHERE p.upi_account_id = a.id AND p.id <> :purchase
            AND p.upi_counted_at >= :cutoff AND p.status IN ({ACTIVE})
        ) < a.daily_payment_limit)
        ORDER BY sort_order, id
    """), {"purchase": purchase["id"], "cutoff": cutoff}).mappings())
    current = next((row for row in rows if row["id"] == purchase["upi_account_id"]), None)
    account = current if current is not None else random.choice(rows) if rows else None
    if current is None or (purchase["upi_counted_at"] or "") < cutoff:
        now = moment.isoformat()
        purchase = one(conn, """
            UPDATE purchases SET upi_account_id = :account, upi_counted_at = :counted, updated_at = :now
            WHERE id = :id RETURNING *
        """, id=purchase["id"], account=account["id"] if account else None, counted=now if account else None, now=now)
    return account, purchase


class CheckoutStore(ShopStore):
    def buyer_plans(self, user_id):
        rows = self.rows(f"""
            SELECT {PLAN_COLUMNS}, (
                SELECT CASE WHEN p.status = 'approving'
                            OR (p.status = 'payment_pending' AND p.review_started_at IS NOT NULL)
                            THEN 'under_review' ELSE p.status END
                FROM purchases p WHERE p.plan_id = plans.id AND p.user_id = :user AND p.status IN ({ACTIVE})
                ORDER BY p.id DESC LIMIT 1
            ) AS user_status
            FROM plans WHERE is_active = 1 AND group_chat_id IS NOT NULL ORDER BY sort_order, id
        """, user=user_id)
        return [public_row(row) for row in rows]

    def open_checkout(self, user_id, plan_id):
        with self.write() as conn:
            lock_upi(conn)
            if not conn.scalar(text("SELECT onboarding_complete FROM settings WHERE id = 1")):
                return purchase_result("shop_closed")
            if not conn.scalar(text("SELECT telegram_id FROM users WHERE telegram_id = :id FOR UPDATE"), {"id": user_id}):
                raise HTTPException(409, "Buyer identity is missing.")
            plan = plan_row(conn, plan_id, lock=True)
            if not plan or not plan["is_active"] or plan["group_chat_id"] is None:
                return purchase_result("unavailable", plan=plan)
            purchase = one(conn, f"""
                SELECT * FROM purchases WHERE user_id = :user AND plan_id = :plan AND status IN ({ACTIVE})
                ORDER BY id DESC LIMIT 1 FOR UPDATE
            """, user=user_id, plan=plan_id)
            if purchase is not None and purchase["status"] != "plan_selected":
                kind = "locked" if purchase["status"] == "approved" else "pending"
                return purchase_result(kind, purchase, plan)
            clear_target(conn, user_id)
            moment = datetime.now(UTC)
            if purchase is None:
                purchase = one(conn, """
                    INSERT INTO purchases (user_id, plan_id, status, screenshot_target, created_at, updated_at)
                    VALUES (:user, :plan, 'plan_selected', 1, :now, :now) RETURNING *
                """, user=user_id, plan=plan_id, now=moment.isoformat())
                kind = "created"
            else:
                purchase = one(conn, """
                    UPDATE purchases SET screenshot_target = 1, updated_at = :now WHERE id = :id RETURNING *
                """, id=purchase["id"], now=moment.isoformat())
                kind = "resend"
            account, purchase = assigned_account(conn, purchase, moment)
            return purchase_result(kind, purchase, plan, account)

    def submit_screenshot(self, user_id, file_id):
        with self.write() as conn:
            if not conn.scalar(text("SELECT onboarding_complete FROM settings WHERE id = 1")):
                return purchase_result("shop_closed")
            conn.execute(text("SELECT telegram_id FROM users WHERE telegram_id = :id FOR UPDATE"), {"id": user_id})
            waiting = one(conn, """
                SELECT * FROM purchases WHERE user_id = :user AND status = 'plan_selected'
                ORDER BY screenshot_target DESC, id DESC LIMIT 1 FOR UPDATE
            """, user=user_id)
            if waiting is None:
                pending = one(conn, """
                    SELECT * FROM purchases WHERE user_id = :user AND status IN ('payment_pending','approving')
                    ORDER BY updated_at DESC, id DESC LIMIT 1
                """, user=user_id)
                return purchase_result("already_pending", pending, plan_row(conn, pending["plan_id"])) if pending else purchase_result("no_selection")
            plan = plan_row(conn, waiting["plan_id"], lock=True)
            if not waiting["screenshot_target"]:
                return purchase_result("choose_again", waiting, plan)
            if not plan or not plan["is_active"] or plan["group_chat_id"] is None:
                changed = one(conn, """
                    UPDATE purchases SET status = 'cancelled', screenshot_target = 0, updated_at = :now
                    WHERE id = :id RETURNING *
                """, id=waiting["id"], now=now_iso())
                return purchase_result("plan_unavailable", changed, plan)
            changed = one(conn, """
                UPDATE purchases SET status = 'payment_pending', screenshot_file_id = :file,
                    screenshot_target = 0, updated_at = :now WHERE id = :id RETURNING *
            """, file=file_id, now=now_iso(), id=waiting["id"])
            return {"kind": "submitted", **bundle_row(conn, changed)}

    def screenshot_hint(self, user_id):
        with self.engine.connect() as conn:
            row = one(conn, """
                SELECT plan_id, screenshot_target FROM purchases WHERE user_id = :user AND status = 'plan_selected'
                ORDER BY screenshot_target DESC, id DESC LIMIT 1
            """, user=user_id)
            if row is None:
                return ["none", None]
            if row["screenshot_target"]:
                return ["send_photo", public_row(plan_row(conn, row["plan_id"]))]
            return ["choose_again", None]

    def revert_screenshot(self, user_id, purchase_id, file_id):
        with self.write() as conn:
            conn.execute(text("SELECT telegram_id FROM users WHERE telegram_id = :id FOR UPDATE"), {"id": user_id})
            current = one(conn, """
                SELECT id FROM purchases WHERE id = :id AND user_id = :user AND status = 'payment_pending'
                AND screenshot_file_id = :file AND review_started_at IS NULL FOR UPDATE
            """, id=purchase_id, user=user_id, file=file_id)
            if current is None or one(conn, "SELECT id FROM admin_messages WHERE purchase_id = :id LIMIT 1", id=purchase_id):
                return False
            # A later checkout selection keeps its screenshot target.
            other = one(conn, "SELECT id FROM purchases WHERE user_id = :user AND screenshot_target = 1 LIMIT 1", user=user_id)
            conn.execute(text("""
                UPDATE purchases SET status = 'plan_selected', screenshot_file_id = NULL, screenshot_path = NULL,
                    screenshot_target = :target, updated_at = :now WHERE id = :id
            """), {"id": purchase_id, "target": int(other is None), "now": now_iso()})
            return True

    def add_mapping(self, purchase_id, chat_id, message_id, *, user_id=None, file_id=None):
        with self.write() as conn:
            if user_id is not None and one(conn, """
                SELECT id FROM purchases WHERE id = :id AND user_id = :user AND screenshot_file_id = :file FOR UPDATE
            """, id=purchase_id, user=user_id, file=file_id) is None:
                raise HTTPException(409, "Screenshot submission changed.")
            conn.execute(text("""
                INSERT INTO admin_messages (purchase_id, chat_id, message_id)
                VALUES (:id, :chat, :message) ON CONFLICT DO NOTHING
            """), {"id": purchase_id, "chat": chat_id, "message": message_id})

    def receipt(self, user_id, purchase_id, message_id):
        with self.write() as conn:
            conn.execute(text("""
                UPDATE purchases SET status_message_id = :msg WHERE id = :id AND user_id = :user
            """), {"id": purchase_id, "user": user_id, "msg": message_id})

    def buyer_invites(self, user_id):
        with self.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT * FROM purchases WHERE user_id = :user AND status = 'approved' ORDER BY id
            """), {"user": user_id}).mappings().all()
            return [{"purchase": public_row(row), "plan": public_row(plan_row(conn, row["plan_id"]))} for row in rows]
