"""Archive Telegram group posts and checkpoint full restores."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

DDL = """
ALTER TABLE settings ADD COLUMN IF NOT EXISTS archive_since timestamptz;
CREATE TABLE IF NOT EXISTS archive_sources (
    group_id integer PRIMARY KEY REFERENCES groups(id),
    replay_until bigint NOT NULL DEFAULT 0,
    cursor_id bigint NOT NULL DEFAULT 0,
    scanned boolean NOT NULL DEFAULT false,
    retired boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS archive_posts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    group_id integer NOT NULL REFERENCES groups(id),
    source_chat bigint,
    source_message bigint,
    posted_at timestamptz NOT NULL DEFAULT now(),
    kind text NOT NULL CHECK (kind IN ('photo','video','document','text')),
    caption text NOT NULL DEFAULT '',
    deleted boolean NOT NULL DEFAULT false,
    object_key text,
    filename text,
    video_attribute bytea,
    mime text,
    UNIQUE (source_chat, source_message)
);
CREATE INDEX IF NOT EXISTS archive_sequence ON archive_posts(group_id, posted_at, source_message, id);
CREATE TABLE IF NOT EXISTS archive_restores (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source integer NOT NULL REFERENCES groups(id),
    destination integer NOT NULL REFERENCES groups(id),
    status text NOT NULL DEFAULT 'queued',
    error text,
    CHECK (source <> destination)
);
CREATE UNIQUE INDEX IF NOT EXISTS archive_one_source ON archive_restores(source) WHERE status <> 'complete';
CREATE UNIQUE INDEX IF NOT EXISTS archive_one_destination ON archive_restores(destination) WHERE status <> 'complete';
CREATE TABLE IF NOT EXISTS archive_deliveries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job integer NOT NULL REFERENCES archive_restores(id),
    post bigint NOT NULL,
    sent boolean NOT NULL DEFAULT false,
    UNIQUE(job, post)
);
CREATE TABLE IF NOT EXISTS reset_media (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    location text NOT NULL CHECK (location IN ('local','s3')),
    name text NOT NULL,
    version text
);
CREATE TABLE IF NOT EXISTS media_cleanup (object_key text PRIMARY KEY);
"""


def upgrade():
    for statement in DDL.split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade():
    op.drop_column("settings", "archive_since")
    for table in (
        "reset_media",
        "media_cleanup",
        "archive_deliveries",
        "archive_restores",
        "archive_posts",
        "archive_sources",
    ):
        op.drop_table(table)
