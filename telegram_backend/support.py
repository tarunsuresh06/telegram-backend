"""Support ticket operations over the backend's shared connection pool."""

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from pydantic.alias_generators import to_camel
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from telegram_backend.support_delivery import DeliveryStore, now_iso

CATEGORY = """
    SELECT c.id, c.name, c.sort_order, c.is_active = 1 AS is_active,
           (SELECT count(*) FROM tickets t WHERE t.category_id = c.id) AS ticket_count
    FROM support_categories c
"""
ORDERS = {
    "open": "t.created_at, t.id",
    "closed": "t.closed_at DESC, t.id DESC",
    "all": "CASE WHEN t.status = 'open' THEN 0 ELSE 1 END, t.updated_at DESC, t.id DESC",
}


def public_row(row):
    return {to_camel(key): value for key, value in row.items()} if row is not None else None


def clean_message(message):
    value = message.strip()
    if not value:
        raise HTTPException(409, "Send a message.")
    if len(value) > 4000 or "\x00" in value:
        raise HTTPException(409, "Send a valid message of 4000 characters or fewer.")
    return value


def inactivity_days(days):
    return days if days is not None and 0 <= days <= 90 else 3


class SupportStore(DeliveryStore):
    def categories(self, active_only):
        condition = "WHERE c.is_active = 1" if active_only else ""
        return [public_row(row) for row in self.rows(f"{CATEGORY} {condition} ORDER BY c.sort_order, c.id")]

    def save_category(self, actor, name, active, category_id=None):
        name = name.strip()
        if not name:
            raise HTTPException(409, "Enter a category name.")
        if len(name) > 40 or len(name.encode()) > 64 or "\x00" in name:
            raise HTTPException(409, "Use a category name of 40 characters or fewer that fits on a button.")
        try:
            with self.write(actor) as conn:
                conn.execute(text("SELECT pg_advisory_xact_lock(498223, 5)"))
                args = {"id": category_id, "name": name, "active": int(active), "now": now_iso()}
                if category_id is None:
                    category_id = conn.execute(text("""
                        INSERT INTO support_categories (name, sort_order, is_active, created_at)
                        VALUES (:name, (SELECT COALESCE(max(sort_order), 0) + 1 FROM support_categories), :active, :now)
                        RETURNING id
                    """), args).scalar_one()
                else:
                    result = conn.execute(text("""
                        UPDATE support_categories SET name = :name, is_active = :active WHERE id = :id
                    """), args)
                    if result.rowcount != 1:
                        raise HTTPException(409, "That category was not found.")
                return public_row(conn.execute(text(f"{CATEGORY} WHERE c.id = :id"), {"id": category_id}).mappings().one())
        except IntegrityError as exc:
            if exc.orig.diag.constraint_name == "support_categories_name_lower":
                raise HTTPException(409, "That category already exists.") from exc
            raise

    def delete_category(self, actor, category_id):
        with self.write(actor) as conn:
            args = {"id": category_id}
            if conn.scalar(text("SELECT id FROM support_categories WHERE id = :id FOR UPDATE"), args) is None:
                raise HTTPException(409, "That category was not found.")
            if conn.scalar(text("SELECT id FROM tickets WHERE category_id = :id LIMIT 1"), args) is not None:
                raise HTTPException(409, "This category is used by tickets. Turn it off instead.")
            conn.execute(text("DELETE FROM ticket_drafts WHERE category_id = :id"), args)
            conn.execute(text("DELETE FROM support_categories WHERE id = :id"), args)

    def auto_close_days(self):
        rows = self.rows("SELECT ticket_auto_close_days FROM settings WHERE id = 1")
        return inactivity_days(rows[0]["ticket_auto_close_days"] if rows else None)

    def set_auto_close_days(self, actor, days):
        with self.write(actor) as conn:
            conn.execute(text("UPDATE settings SET ticket_auto_close_days = :days WHERE id = 1"), {"days": days})

    def upsert_support_user(self, user_id, identity):
        with self.write() as conn:
            conn.execute(text("""
                INSERT INTO users (telegram_id, username, first_name, last_name, created_at, updated_at)
                VALUES (:id, :username, :first_name, :last_name, :now, :now)
                ON CONFLICT (telegram_id) DO UPDATE SET username = excluded.username,
                    first_name = excluded.first_name, last_name = excluded.last_name, updated_at = excluded.updated_at
            """), {"id": user_id, "now": now_iso(), **identity})

    def draft(self, user_id):
        rows = self.rows("""
            SELECT d.user_id, d.category_id, c.name AS category_name, c.is_active = 1 AS category_active
            FROM ticket_drafts d JOIN support_categories c ON c.id = d.category_id WHERE d.user_id = :user
        """, user=user_id)
        return public_row(rows[0]) if rows else None

    def set_draft(self, user_id, category_id):
        with self.write() as conn:
            args = {"user": user_id, "category": category_id, "now": now_iso()}
            if conn.scalar(text("SELECT id FROM tickets WHERE user_id = :user AND status = 'open'"), args):
                return "already_open"
            if conn.scalar(text("SELECT id FROM support_categories WHERE id = :category AND is_active = 1 FOR SHARE"), args) is None:
                return "unavailable"
            conn.execute(text("""
                INSERT INTO ticket_drafts (user_id, category_id, created_at) VALUES (:user, :category, :now)
                ON CONFLICT (user_id) DO UPDATE SET category_id = EXCLUDED.category_id, created_at = EXCLUDED.created_at
            """), args)
            return "ready"

    def clear_draft(self, user_id):
        with self.write() as conn:
            conn.execute(text("DELETE FROM ticket_drafts WHERE user_id = :user"), {"user": user_id})

    def open_ticket(self, user_id):
        rows = self.rows("SELECT * FROM tickets WHERE user_id = :user AND status = 'open'", user=user_id)
        return public_row(rows[0]) if rows else None

    def create_ticket(self, user_id, category_id, message):
        try:
            message = clean_message(message)
        except HTTPException:
            return ["empty" if not message.strip() else "too_long", None]
        args = {"user": user_id, "category": category_id, "message": message, "now": now_iso()}
        with self.write() as conn:
            if conn.scalar(text("SELECT id FROM tickets WHERE user_id = :user AND status = 'open'"), args):
                return ["already_open", None]
            category = conn.scalar(text("SELECT name FROM support_categories WHERE id = :category AND is_active = 1 FOR SHARE"), args)
            if category is None:
                return ["unavailable", None]
            row = conn.execute(text("""
                INSERT INTO tickets (user_id, category_id, category_name, status, created_at, last_user_message_at, updated_at)
                VALUES (:user, :category, :name, 'open', :now, :now, :now)
                ON CONFLICT (user_id) WHERE status = 'open' DO NOTHING RETURNING *
            """), {**args, "name": category}).mappings().first()
            if row is None:
                return ["already_open", None]
            conn.execute(text("""
                INSERT INTO ticket_messages (ticket_id, sender, message, created_at)
                VALUES (:ticket, 'user', :message, :now)
            """), {**args, "ticket": row["id"]})
            conn.execute(text("DELETE FROM ticket_drafts WHERE user_id = :user"), args)
            return ["created", public_row(row)]

    def ticket(self, ticket_id):
        rows = self.rows("SELECT * FROM tickets WHERE id = :id", id=ticket_id)
        return public_row(rows[0]) if rows else None

    def tickets(self, status, limit):
        condition = "" if status == "all" else "WHERE t.status = :status"
        rows = self.rows(f"""
            SELECT t.*, u.username, u.first_name, u.last_name
            FROM tickets t JOIN users u ON u.telegram_id = t.user_id
            {condition} ORDER BY {ORDERS[status]} LIMIT :limit
        """, status=status, limit=limit)
        result = []
        for row in rows:
            ticket = dict(row)
            user = {key: ticket.pop(key) for key in ("username", "first_name", "last_name")}
            user["telegram_id"] = ticket["user_id"]
            result.append({"ticket": public_row(ticket), "user": public_row(user)})
        return result

    def count_open(self):
        return self.rows("SELECT count(*) AS count FROM tickets WHERE status = 'open'")[0]["count"]

    def buyer(self, ticket_id):
        rows = self.rows("""
            SELECT u.telegram_id, u.username, u.first_name, u.last_name
            FROM tickets t JOIN users u ON u.telegram_id = t.user_id WHERE t.id = :id
        """, id=ticket_id)
        return public_row(rows[0]) if rows else None

    def messages(self, ticket_id):
        return [public_row(row) for row in self.rows(
            "SELECT * FROM ticket_messages WHERE ticket_id = :id ORDER BY id", id=ticket_id
        )]

    def add_message(self, ticket_id, message, *, actor=None, user_id=None, label=None):
        body = clean_message(message)
        sender = "staff" if user_id is None else "user"
        with self.write(actor) as conn:
            if actor is not None:
                label = conn.scalar(text("SELECT username FROM staff WHERE id = :id"), {"id": actor})
            if sender == "staff":
                label = (label or "").replace("\x00", "").strip()[:80] or "Staff"
            args = {"id": ticket_id, "user": user_id, "message": body, "label": label, "now": now_iso(), "sender": sender}
            owner_condition = "AND user_id = :user" if user_id is not None else ""
            user_activity = ", last_user_message_at = :now" if user_id is not None else ""
            changed = conn.execute(text(f"""
                UPDATE tickets SET updated_at = :now {user_activity}
                WHERE id = :id AND status = 'open' {owner_condition}
            """), args)
            if changed.rowcount != 1:
                return None
            row = conn.execute(text("""
                INSERT INTO ticket_messages (ticket_id, sender, message, created_at, staff_label)
                VALUES (:id, :sender, :message, :now, :label) RETURNING *
            """), args).mappings().one()
            if sender == "staff":
                conn.execute(text("INSERT INTO support_delivery_jobs (ticket_id, message_id) VALUES (:ticket, :message)"),
                             {"ticket": ticket_id, "message": row["id"]})
            return public_row(row)

    def close_ticket(self, ticket_id, actor=None):
        notice = f"Ticket #{ticket_id} is closed. Send /support if you need to open a new one."
        with self.write(actor) as conn:
            return self._close(conn, ticket_id, notice, now_iso(), cutoff=None)

    def _close(self, conn, ticket_id, notice, now, cutoff):
        condition = "AND last_user_message_at <= :cutoff" if cutoff is not None else ""
        params = {"id": ticket_id, "notice": notice, "now": now, "cutoff": cutoff}
        row = conn.execute(text(f"""
            UPDATE tickets SET status = 'closed', closed_at = :now, updated_at = :now, pending_notice = :notice
            WHERE id = :id AND status = 'open' {condition} RETURNING *
        """), params).mappings().first()
        if row is not None:
            conn.execute(text("INSERT INTO support_delivery_jobs (ticket_id, notice) VALUES (:id, :notice)"), params)
        return public_row(row)

    def maintain(self):
        with self.write() as conn:
            self.recover(conn)
            days = inactivity_days(conn.scalar(text("SELECT ticket_auto_close_days FROM settings WHERE id = 1")))
            if days == 0:
                return 0
            now = datetime.now(UTC)
            cutoff = (now - timedelta(days=days)).isoformat()
            ids = list(conn.execute(text("""
                SELECT id FROM tickets WHERE status = 'open' AND last_user_message_at <= :cutoff
                ORDER BY last_user_message_at, id LIMIT 100 FOR UPDATE SKIP LOCKED
            """), {"cutoff": cutoff}).scalars())
            unit = "day" if days == 1 else "days"
            for ticket_id in ids:
                notice = (f"Ticket #{ticket_id} was closed after {days} {unit} with no reply from you. "
                          "Send /support to open a new one.")
                self._close(conn, ticket_id, notice, now.isoformat(), cutoff)
            return len(ids)

    def map_notification(self, ticket_id, chat, message):
        with self.write() as conn:
            conn.execute(text("""
                INSERT INTO ticket_notifications (ticket_id, chat_id, message_id) VALUES (:ticket, :chat, :message)
                ON CONFLICT (chat_id, message_id) DO NOTHING
            """), {"ticket": ticket_id, "chat": chat, "message": message})

    def notification(self, chat, message):
        rows = self.rows("""
            SELECT t.* FROM tickets t JOIN ticket_notifications n ON t.id = n.ticket_id
            WHERE n.chat_id = :chat AND n.message_id = :message
        """, chat=chat, message=message)
        return public_row(rows[0]) if rows else None
