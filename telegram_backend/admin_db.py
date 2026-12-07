"""PostgreSQL operations used by the one-off content and SQLite imports."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg
from psycopg import sql
from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row

MAX_PROOF_IMAGES = 5


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Settings:
    welcome_message: str
    short_info: str
    upi_id: str
    upi_qr_path: str | None


@dataclass(frozen=True)
class PlanSeed:
    name: str
    description: str
    price_inr: int
    group_chat_id: int
    sort_order: int


class Repository:
    def __init__(self, database_url: str, *, schema: str = "public") -> None:
        self.database_url = database_url
        self.schema = schema

    def check_schema_revision(self) -> None:
        """Verify the shared schema before importing SQLite rows."""
        try:
            with self._transaction() as conn:
                revisions = [row["version_num"] for row in conn.execute("SELECT version_num FROM alembic_version")]
        except UndefinedTable:
            revisions = []
        if revisions not in (["0003"], ["0004"], ["0005"]):
            found = ", ".join(revisions) or "none"
            raise RuntimeError(
                f"The database schema is at revision {found}, but this import needs 0003, 0004 or 0005. "
                "Run the telegram-backend migration command first."
            )

    def _connect_raw(self):
        raw = psycopg.connect(
            self.database_url,
            autocommit=True,
            row_factory=dict_row,
            connect_timeout=10,
        )
        raw.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
        return raw

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        raw = self._connect_raw()
        try:
            with raw.transaction():
                yield raw
        finally:
            raw.close()

    def save_settings(self, settings: Settings) -> None:
        qr_path = settings.upi_qr_path.strip() if settings.upi_qr_path else None
        now = utcnow_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE settings
                SET welcome_message = %s, short_info = %s, upi_id = %s, upi_qr_path = %s
                WHERE id = 1
                """,
                (settings.welcome_message, settings.short_info, settings.upi_id, qr_path or None),
            )
            _upsert_message(conn, "welcome", settings.welcome_message, now)
            _upsert_message(conn, "short_info", settings.short_info, now)

    def complete_onboarding(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE settings
                SET onboarding_complete = 1, onboarding_step = 'done'
                WHERE id = 1
                """
            )

    def reset_onboarding(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE settings SET onboarding_step = 'messages', onboarding_complete = 0 WHERE id = 1"
            )

    def import_seed_upi(self, upi_id: str, qr_path: str | None, *, replace: bool) -> None:
        """Load the single UPI from a content file into the shared account list."""
        text = upi_id.strip()
        if not text:
            return
        now = utcnow_iso()
        with self._transaction() as conn:
            total = conn.execute("SELECT COUNT(*) AS total FROM upi_accounts").fetchone()
            if int(total["total"]) and not replace:
                return
            if replace:
                referenced = {
                    row["upi_account_id"]
                    for row in conn.execute(
                        """
                        SELECT DISTINCT upi_account_id FROM purchases
                        WHERE upi_account_id IS NOT NULL
                        """
                    )
                }
                for row in conn.execute("SELECT id FROM upi_accounts").fetchall():
                    if row["id"] in referenced:
                        conn.execute(
                            "UPDATE upi_accounts SET is_active = 0, updated_at = %s WHERE id = %s",
                            (now, row["id"]),
                        )
                    else:
                        conn.execute("DELETE FROM upi_accounts WHERE id = %s", (row["id"],))
            conn.execute(
                """
                INSERT INTO upi_accounts (
                    upi_id, qr_path, daily_payment_limit, is_active, sort_order,
                    created_at, updated_at
                ) VALUES (%s, %s, NULL, 1, 1, %s, %s)
                """,
                (text, qr_path or None, now, now),
            )
            _mirror_primary_upi(conn)

    def replace_proofs(self, paths: list[str]) -> None:
        if len(paths) > MAX_PROOF_IMAGES:
            raise ValueError(f"At most {MAX_PROOF_IMAGES} proof images are allowed.")
        with self._transaction() as conn:
            conn.execute("DELETE FROM proof_images")
            for index, path in enumerate(paths):
                conn.execute(
                    """
                    INSERT INTO proof_images (file_path, sort_order, is_active)
                    VALUES (%s, %s, 1)
                    """,
                    (path, index),
                )

    def count_plans(self) -> int:
        with self._transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS total FROM plans").fetchone()
        return int(row["total"])

    def import_plans(self, plans: list[PlanSeed], *, replace: bool) -> None:
        """Insert or update plans by name. Replace hides plans missing from the file."""
        names = [plan.name for plan in plans]
        if len(names) != len(set(names)):
            raise ValueError("Plan names must be unique.")
        now = utcnow_iso()
        with self._transaction() as conn:
            if replace:
                if names:
                    placeholders = ",".join("%s" for _ in names)
                    conn.execute(
                        f"""
                        UPDATE plans
                        SET is_active = 0, updated_at = %s
                        WHERE name NOT IN ({placeholders})
                        """,
                        (now, *names),
                    )
                else:
                    conn.execute(
                        "UPDATE plans SET is_active = 0, updated_at = %s",
                        (now,),
                    )
            for plan in plans:
                _ensure_group(conn, plan.group_chat_id, now)
                existing = conn.execute(
                    "SELECT id FROM plans WHERE name = %s",
                    (plan.name,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO plans (
                            name, description, price_inr, group_chat_id, is_active,
                            sort_order, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, 1, %s, %s, %s)
                        """,
                        (
                            plan.name,
                            plan.description,
                            plan.price_inr,
                            plan.group_chat_id,
                            plan.sort_order,
                            now,
                            now,
                        ),
                    )
                    continue
                conn.execute(
                    """
                    UPDATE plans
                    SET description = %s, price_inr = %s, group_chat_id = %s, is_active = 1,
                        sort_order = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        plan.description,
                        plan.price_inr,
                        plan.group_chat_id,
                        plan.sort_order,
                        now,
                        existing["id"],
                    ),
                )

    def count_staff(self) -> int:
        with self._transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS total FROM staff").fetchone()
        return int(row["total"])

    def has_groups(self) -> bool:
        with self._transaction() as conn:
            return conn.execute("SELECT EXISTS (SELECT 1 FROM groups) AS found").fetchone()["found"]


def _mirror_primary_upi(conn: psycopg.Connection) -> None:
    row = conn.execute(
        """
        SELECT upi_id, qr_path FROM upi_accounts
        WHERE is_active = 1
        ORDER BY sort_order, id
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        conn.execute("UPDATE settings SET upi_id = '', upi_qr_path = NULL WHERE id = 1")
        return
    conn.execute(
        "UPDATE settings SET upi_id = %s, upi_qr_path = %s WHERE id = 1",
        (row["upi_id"], row["qr_path"]),
    )


def _upsert_message(conn: psycopg.Connection, key: str, body: str, now: str) -> None:
    conn.execute(
        """
        INSERT INTO messages (key, body, updated_at)
        VALUES (%s, %s, %s)
        ON CONFLICT(key) DO UPDATE SET
            body = excluded.body,
            updated_at = excluded.updated_at
        """,
        (key, body, now),
    )


def _ensure_group(conn: psycopg.Connection, chat_id: int, now: str) -> None:
    conn.execute(
        """
        INSERT INTO groups (chat_id, title, created_at, updated_at)
        VALUES (%s, '', %s, %s)
        ON CONFLICT(chat_id) DO NOTHING
        """,
        (chat_id, now, now),
    )
