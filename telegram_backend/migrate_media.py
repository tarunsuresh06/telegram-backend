"""Copy active-schema legacy media into MinIO and update matching references."""

from sqlalchemy import create_engine, text

from telegram_backend.config import migration_database_url
from telegram_backend.media import MEDIA_COLUMNS, lock_upi
from telegram_backend.media_store import image_suffix, read_image, store_image


def main() -> None:
    engine = create_engine(migration_database_url().replace("postgresql://", "postgresql+psycopg://", 1))
    try:
        for folder, columns in MEDIA_COLUMNS.items():
            query = " UNION ".join(
                f"SELECT {column} AS reference FROM {table} WHERE {column} IS NOT NULL AND {column} NOT LIKE 's3:%'"
                for table, column in columns
            )
            with engine.connect() as conn:
                references = list(conn.execute(text(query)).scalars())
            for source in references:
                _, data, _ = read_image(source, folder)
                target = store_image(folder, data, image_suffix(data))
                if read_image(target, folder)[1] != data:
                    raise RuntimeError("Copied image failed read-back verification.")
                with engine.begin() as conn:
                    if folder == "qr":
                        lock_upi(conn)
                    for table, column in columns:
                        conn.execute(text(f"UPDATE {table} SET {column} = :target WHERE {column} = :source"),
                                     {"target": target, "source": source})
            print(f"Verified {len(references)} legacy {folder} references.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
