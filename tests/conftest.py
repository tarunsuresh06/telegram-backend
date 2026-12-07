import os
from uuid import uuid4

import pytest
from psycopg import sql

from telegram_backend.admin_db import Repository
from telegram_backend.migrate import upgrade_to_head


@pytest.fixture
def repository():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database.")
    schema = f"t{uuid4().hex}"
    repo = Repository(url, schema=schema)
    try:
        upgrade_to_head(url, schema)
        yield repo
    finally:
        with repo._transaction() as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
