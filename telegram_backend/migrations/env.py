"""Alembic environment for the shared PostgreSQL database."""

from logging.config import fileConfig

import psycopg
from alembic import context
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from telegram_backend.config import migration_database_url

# Any fixed number works. It only has to be the same for every process that migrates.
MIGRATION_LOCK_KEY = 7_340_117

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def _database_url() -> str:
    return config.attributes.get("database_url") or migration_database_url()


def _schema() -> str:
    return config.attributes.get("schema") or "public"


def run_migrations_offline() -> None:
    context.configure(
        url="postgresql+psycopg://",
        literal_binds=True,
        version_table_schema=_schema(),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _database_url()
    schema = _schema()
    # psycopg reads the URL itself, so it is used exactly as the bot uses it.
    engine = create_engine(
        "postgresql+psycopg://",
        creator=lambda: psycopg.connect(url, connect_timeout=10),
        poolclass=NullPool,
    )
    try:
        with engine.connect() as connection:
            quoted = connection.dialect.identifier_preparer.quote(schema)
            if schema != "public":
                connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {quoted}"))
            connection.execute(text(f"SET search_path TO {quoted}"))
            connection.commit()

            context.configure(connection=connection, version_table_schema=schema)
            with context.begin_transaction():
                connection.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": MIGRATION_LOCK_KEY},
                )
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
