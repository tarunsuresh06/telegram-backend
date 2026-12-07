"""Bring the shared PostgreSQL schema up to date.

This repo owns the schema. Other services that use the same database expect it
to be at the latest revision and do not migrate it themselves.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def alembic_config(database_url: str, schema: str = "public") -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["database_url"] = database_url
    config.attributes["schema"] = schema
    return config


def upgrade_to_head(database_url: str, schema: str = "public") -> None:
    command.upgrade(alembic_config(database_url, schema), "head")


if __name__ == "__main__":
    from telegram_backend.config import migration_database_url

    upgrade_to_head(migration_database_url())
    print("Database migrations are current.")
