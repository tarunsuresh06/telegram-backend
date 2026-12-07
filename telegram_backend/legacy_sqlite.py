"""Copy an existing SQLite shop into an empty PostgreSQL database."""

import sqlite3
from pathlib import Path

from telegram_backend.admin_db import Repository

_TABLES = (
    "users",
    "plans",
    "groups",
    "upi_accounts",
    "proof_images",
    "purchases",
    "admin_messages",
    "staff",
)
_SEQUENCES = (
    "plans",
    "groups",
    "upi_accounts",
    "proof_images",
    "purchases",
    "admin_messages",
    "staff",
)


def import_sqlite_if_empty(repository: Repository, sqlite_path: Path) -> int:
    """Copy rows once. An empty shop stays empty, and later panel edits are kept."""
    if repository.schema != "public" or not sqlite_path.is_file():
        return 0
    if repository.count_staff() or repository.has_groups() or repository.count_plans():
        return 0
    source = sqlite3.connect(sqlite_path)
    source.row_factory = sqlite3.Row
    try:
        with repository._transaction() as conn:
            copied = 0
            for table in _TABLES:
                copied += _copy_table(source, conn, table)
            _copy_settings(source, conn)
            _copy_messages(source, conn)
            for table in _SEQUENCES:
                _reset_sequence(conn, table)
        return copied
    finally:
        source.close()


def _copy_table(source: sqlite3.Connection, conn, table: str) -> int:
    columns = _sqlite_columns(source, table)
    if not columns:
        return 0
    rows = source.execute(f"SELECT * FROM {table}").fetchall()
    if not rows:
        return 0
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    statement = f"INSERT INTO {table} ({names}) VALUES ({placeholders})"
    for row in rows:
        conn.execute(statement, [row[name] for name in columns])
    return len(rows)


def _copy_settings(source: sqlite3.Connection, conn) -> None:
    row = source.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    if row is None:
        return
    columns = [name for name in row.keys() if name != "id"]
    assignments = ", ".join(f"{name} = %s" for name in columns)
    conn.execute(
        f"UPDATE settings SET {assignments} WHERE id = 1",
        [row[name] for name in columns],
    )


def _copy_messages(source: sqlite3.Connection, conn) -> None:
    if "messages" not in _sqlite_tables(source):
        return
    for row in source.execute("SELECT key, body, updated_at FROM messages"):
        conn.execute(
            """
            INSERT INTO messages (key, body, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE SET
                body = excluded.body,
                updated_at = excluded.updated_at
            """,
            (row["key"], row["body"], row["updated_at"]),
        )


def _reset_sequence(conn, table: str) -> None:
    conn.execute(
        f"""
        SELECT setval(
            pg_get_serial_sequence('{table}', 'id'),
            GREATEST((SELECT COALESCE(MAX(id), 1) FROM {table}), 1),
            (SELECT COUNT(*) > 0 FROM {table})
        )
        """
    ).fetchone()


def _sqlite_tables(source: sqlite3.Connection) -> set[str]:
    rows = source.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row["name"] for row in rows}


def _sqlite_columns(source: sqlite3.Connection, table: str) -> list[str]:
    if table not in _sqlite_tables(source):
        return []
    return [row["name"] for row in source.execute(f"PRAGMA table_info({table})")]


def main() -> None:
    import argparse

    from telegram_backend.config import migration_database_url

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sqlite_path", type=Path, help="Path to the legacy bot.db")
    args = parser.parse_args()
    if not args.sqlite_path.is_file():
        parser.error(f"SQLite file not found: {args.sqlite_path}")
    repository = Repository(migration_database_url())
    repository.check_schema_revision()
    copied = import_sqlite_if_empty(repository, args.sqlite_path)
    print(f"Copied {copied} legacy rows.")


if __name__ == "__main__":
    main()
