"""Credentials for explicit database administration."""

import os


def migration_database_url() -> str:
    url = os.getenv("MIGRATION_DATABASE_URL", "").strip()
    if not url:
        raise SystemExit("MIGRATION_DATABASE_URL is required for database administration.")
    return url
