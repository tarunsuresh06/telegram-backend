"""Staff credentials and account storage for the private panel API."""

import re
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import pbkdf2_hmac
from hmac import compare_digest
from secrets import token_bytes

from fastapi import HTTPException
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import IntegrityError

from telegram_backend.reads import StaffIdentity

COLUMNS = "id, username, created_at"
HASH_FORMAT = re.compile(r"pbkdf2_sha256\$([0-9]+)\$((?:[0-9a-fA-F]{2})+)\$([0-9a-fA-F]{64})")


def password_bytes(password: str) -> bytes:
    # Match Node's UTF-8 encoding for unpaired UTF-16 surrogates.
    return password.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode()


def hash_password(password: str) -> str:
    salt = token_bytes(16)
    digest = pbkdf2_hmac("sha256", password_bytes(password), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    match = HASH_FORMAT.fullmatch(stored)
    if not match:
        return False
    rounds, salt, digest = match.groups()
    rounds = rounds.lstrip("0")
    if not rounds or len(rounds) > 8 or int(rounds) > 10_000_000:
        return False
    actual = pbkdf2_hmac("sha256", password_bytes(password), bytes.fromhex(salt), int(rounds))
    return compare_digest(actual, bytes.fromhex(digest))


def require_staff(connection: Connection, actor: int) -> None:
    if connection.scalar(text("SELECT id FROM staff WHERE id = :id"), {"id": actor}) is None:
        raise HTTPException(403, "An active staff account is required.")


class StaffStore:
    def __init__(self, engine: Engine):
        self.engine = engine

    @contextmanager
    def write(self):
        with self.engine.begin() as connection:
            connection.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE"))
            # Serialize staff writes, including first-account setup on an empty table.
            connection.execute(text("LOCK TABLE staff IN SHARE ROW EXCLUSIVE MODE"))
            yield connection

    def count(self) -> int:
        with self.engine.connect() as connection:
            return connection.execute(text("SELECT count(*) FROM staff")).scalar_one()

    def by_id(self, staff_id: int) -> StaffIdentity | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                text(f"SELECT {COLUMNS} FROM staff WHERE id = :id"), {"id": staff_id}
            ).mappings().one_or_none()
        return StaffIdentity.model_validate(row) if row else None

    def list(self, actor: int) -> list[StaffIdentity]:
        # Use a single snapshot for authorization and the returned rows.
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"SELECT {COLUMNS} FROM staff WHERE EXISTS "
                     "(SELECT 1 FROM staff WHERE id = :actor) ORDER BY username"),
                {"actor": actor},
            ).mappings().all()
        if not rows:
            raise HTTPException(403, "An active staff account is required.")
        return [StaffIdentity.model_validate(row) for row in rows]

    def login(self, username: str, password: str) -> StaffIdentity | None:
        if "\x00" in username:
            return None
        with self.engine.connect() as connection:
            row = connection.execute(
                text(f"SELECT {COLUMNS}, password_hash FROM staff WHERE lower(username) = lower(:username)"),
                {"username": username.strip()},
            ).mappings().one_or_none()
        return StaffIdentity.model_validate(row) if row and verify_password(password, row["password_hash"]) else None

    def create(self, username: str, password: str, actor: int | None = None) -> StaffIdentity:
        username = username.strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{3,32}", username):
            raise HTTPException(422, "Username must be 3 to 32 letters, numbers, or underscores.")
        if not 8 <= len(password) <= 200:
            raise HTTPException(422, "Password must be 8 to 200 characters.")
        password_hash = hash_password(password)
        try:
            with self.write() as connection:
                if actor is not None:
                    require_staff(connection, actor)
                elif connection.scalar(text("SELECT EXISTS (SELECT 1 FROM staff)")):
                    raise HTTPException(409, "A staff account already exists.")
                row = connection.execute(
                    text(f"""
                        INSERT INTO staff (username, password_hash, created_at, updated_at)
                        VALUES (:username, :password_hash, :now, :now) RETURNING {COLUMNS}
                    """),
                    {"username": username, "password_hash": password_hash, "now": datetime.now(UTC).isoformat()},
                ).mappings().one()
                return StaffIdentity.model_validate(row)
        except IntegrityError as error:
            if getattr(error.orig, "sqlstate", None) == "23505":
                raise HTTPException(409, f"The username {username} is already in use.") from error
            raise

    def change_password(self, actor: int, current: str, new: str | None) -> bool:
        with self.write() as connection:
            stored = connection.scalar(text("SELECT password_hash FROM staff WHERE id = :id"), {"id": actor})
            if stored is None:
                raise HTTPException(403, "An active staff account is required.")
            if not verify_password(current, stored):
                return False
            if new is not None:
                if not 8 <= len(new) <= 200:
                    raise HTTPException(422, "Password must be 8 to 200 characters.")
                connection.execute(
                    text("UPDATE staff SET password_hash = :hash, updated_at = :now WHERE id = :id"),
                    {"id": actor, "hash": hash_password(new), "now": datetime.now(UTC).isoformat()},
                )
            return True

    def delete(self, actor: int, staff_id: int) -> None:
        with self.write() as connection:
            require_staff(connection, actor)
            if actor == staff_id:
                raise HTTPException(409, "You cannot remove the account you are using.")
            if connection.scalar(text("SELECT count(*) FROM staff")) <= 1:
                raise HTTPException(409, "The last staff account cannot be removed.")
            deleted = connection.execute(text("DELETE FROM staff WHERE id = :id"), {"id": staff_id})
            if deleted.rowcount != 1:
                raise HTTPException(404, "Staff account not found.")
