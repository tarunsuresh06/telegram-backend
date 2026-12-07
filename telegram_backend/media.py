"""UPI configuration and media references owned by the private API."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import Field, StringConstraints, field_validator
from sqlalchemy import text

from telegram_backend.media_store import REFERENCE, store_image
from telegram_backend.reads import ReadModel
from telegram_backend.shop import ShopStore, WriteModel

Folder = Literal["qr", "proofs", "screenshots"]
UPI_COLUMNS = "id, upi_id, qr_path, daily_payment_limit, is_active <> 0 AS is_active, sort_order"
MAX_PROOFS = 5
MEDIA_COLUMNS = {
    "qr": (("upi_accounts", "qr_path"), ("settings", "upi_qr_path")),
    "proofs": (("proof_images", "file_path"),),
    "screenshots": (("purchases", "screenshot_path"),),
}


class UpiAccount(ReadModel):
    id: int
    upi_id: str
    qr_path: str | None
    daily_payment_limit: int | None
    is_active: bool
    sort_order: int


class UpiUsage(ReadModel):
    account: UpiAccount
    used_in24h: int = Field(serialization_alias="usedIn24h")


class UpiInput(WriteModel):
    upi_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00]+$")]
    daily_payment_limit: Annotated[int, Field(ge=1, le=1_000_000)] | None
    is_active: bool
    qr_path: str | None = None

    @field_validator("qr_path")
    @classmethod
    def valid_qr(cls, value: str | None) -> str | None:
        if value is not None and (not value.startswith("s3:qr/") or not REFERENCE.fullmatch(value)):
            raise ValueError("Invalid QR object reference.")
        return value


class Proof(ReadModel):
    id: int
    file_path: str
    sort_order: int


def lock_upi(conn):
    # The bot takes the same lock while choosing a checkout account.
    conn.execute(text("SELECT pg_advisory_xact_lock(498223, 3)"))


def mirror_upi(conn):
    conn.execute(text("""
        WITH primary_upi AS (
            SELECT upi_id, qr_path FROM upi_accounts WHERE is_active = 1 ORDER BY sort_order, id LIMIT 1
        )
        UPDATE settings SET upi_id = COALESCE((SELECT upi_id FROM primary_upi), ''),
                            upi_qr_path = (SELECT qr_path FROM primary_upi)
        WHERE id = 1
    """))


class MediaStore(ShopStore):
    def accounts(self) -> list[UpiAccount]:
        return [UpiAccount.model_validate(row) for row in self.rows(
            f"SELECT {UPI_COLUMNS} FROM upi_accounts ORDER BY sort_order, id"
        )]

    def account(self, account_id: int) -> UpiAccount | None:
        rows = self.rows(f"SELECT {UPI_COLUMNS} FROM upi_accounts WHERE id = :id", id=account_id)
        return UpiAccount.model_validate(rows[0]) if rows else None

    def usage(self) -> list[UpiUsage]:
        cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
        return [UpiUsage(account=UpiAccount.model_validate(row), used_in24h=row["used"]) for row in self.rows(f"""
            SELECT {UPI_COLUMNS}, (
                SELECT count(*) FROM purchases WHERE upi_account_id = upi_accounts.id AND upi_counted_at >= :cutoff
            ) AS used FROM upi_accounts ORDER BY sort_order, id
        """, cutoff=cutoff)]

    def save_account(self, actor: int, data: UpiInput, account_id: int | None = None) -> UpiAccount:
        values = data.model_dump()
        values.update(id=account_id, now=datetime.now(UTC).isoformat(), is_active=int(data.is_active),
                      replace_qr="qr_path" in data.model_fields_set)
        with self.write(actor) as conn:
            lock_upi(conn)
            if account_id is None:
                query = """
                    INSERT INTO upi_accounts (upi_id, qr_path, daily_payment_limit, is_active, sort_order, created_at, updated_at)
                    VALUES (:upi_id, :qr_path, :daily_payment_limit, :is_active,
                            (SELECT COALESCE(max(sort_order), 0) + 1 FROM upi_accounts), :now, :now)
                """
            else:
                query = """
                    UPDATE upi_accounts SET upi_id = :upi_id, daily_payment_limit = :daily_payment_limit,
                           is_active = :is_active, updated_at = :now,
                           qr_path = CASE WHEN :replace_qr THEN :qr_path ELSE qr_path END
                    WHERE id = :id
                """
            row = conn.execute(text(f"{query} RETURNING {UPI_COLUMNS}"), values).mappings().first()
            if row is None:
                raise HTTPException(404, "UPI account not found.")
            mirror_upi(conn)
            return UpiAccount.model_validate(row)

    def clear_qr(self, actor: int, account_id: int) -> None:
        with self.write(actor) as conn:
            lock_upi(conn)
            result = conn.execute(text("""
                UPDATE upi_accounts SET qr_path = NULL, updated_at = :now WHERE id = :id
            """), {"id": account_id, "now": datetime.now(UTC).isoformat()})
            if result.rowcount != 1:
                raise HTTPException(404, "UPI account not found.")
            mirror_upi(conn)

    def delete_account(self, actor: int, account_id: int) -> UpiAccount:
        with self.write(actor) as conn:
            lock_upi(conn)
            row = conn.execute(text(f"SELECT {UPI_COLUMNS} FROM upi_accounts WHERE id = :id"),
                               {"id": account_id}).mappings().first()
            if row is None:
                raise HTTPException(404, "UPI account not found.")
            if conn.execute(text("SELECT 1 FROM purchases WHERE upi_account_id = :id LIMIT 1"),
                            {"id": account_id}).first():
                raise HTTPException(409, f"{row['upi_id']} has a payment, so it cannot be deleted. Turn off Active to hide it.")
            conn.execute(text("DELETE FROM upi_accounts WHERE id = :id"), {"id": account_id})
            mirror_upi(conn)
            return UpiAccount.model_validate(row)

    def proofs(self) -> list[Proof]:
        return [Proof.model_validate(row) for row in self.rows(
            "SELECT id, file_path, sort_order FROM proof_images WHERE is_active = 1 ORDER BY sort_order, id"
        )]

    def add_proof(self, actor: int, data: bytes, suffix: str) -> Proof:
        with self.write(actor) as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(498223, 4)"))
            if conn.execute(text("SELECT count(*) FROM proof_images WHERE is_active = 1")).scalar_one() >= MAX_PROOFS:
                raise HTTPException(409, f"At most {MAX_PROOFS} proof images are allowed.")
            row = conn.execute(text("""
                INSERT INTO proof_images (file_path, sort_order, is_active)
                VALUES (:ref, (SELECT COALESCE(max(sort_order), -1) + 1 FROM proof_images), 1)
                RETURNING id, file_path, sort_order
            """), {"ref": store_image("proofs", data, suffix)}).mappings().one()
            return Proof.model_validate(row)

    def change_proof(self, actor: int, proof_id: int, direction: int | None) -> None:
        with self.write(actor) as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(498223, 4)"))
            ids = list(conn.execute(text(
                "SELECT id FROM proof_images WHERE is_active = 1 ORDER BY sort_order, id"
            )).scalars())
            if proof_id not in ids:
                raise HTTPException(404, "Proof image not found.")
            index = ids.index(proof_id)
            if direction is None:
                conn.execute(text("DELETE FROM proof_images WHERE id = :id"), {"id": proof_id})
                ids.pop(index)
            elif 0 <= index + direction < len(ids):
                other = index + direction
                ids[index], ids[other] = ids[other], ids[index]
            else:
                return
            if ids:
                conn.execute(text("UPDATE proof_images SET sort_order = :position WHERE id = :id"), [
                    {"position": position, "id": item} for position, item in enumerate(ids)
                ])

    def attach_screenshot(self, purchase_id: int, file_id: str, reference: str) -> None:
        with self.write() as conn:
            result = conn.execute(text("""
                UPDATE purchases SET screenshot_path = :ref, updated_at = :now
                WHERE id = :id AND status = 'payment_pending' AND screenshot_file_id = :file_id
            """), {"ref": reference, "now": datetime.now(UTC).isoformat(), "id": purchase_id, "file_id": file_id})
            if result.rowcount != 1:
                raise HTTPException(409, "Screenshot submission changed.")

    def referenced(self, folder: Folder, reference: str, *, active_proofs: bool) -> bool:
        query = " UNION ALL ".join(
            f"SELECT 1 FROM {table} WHERE {column} = :ref"
            + (" AND is_active = 1" if active_proofs and table == "proof_images" else "")
            for table, column in MEDIA_COLUMNS[folder]
        )
        return bool(self.rows(f"{query} LIMIT 1", ref=reference))
