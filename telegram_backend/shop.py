"""Shop configuration and catalog writes for the private API."""

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from telegram_backend.reads import GROUP_COLUMNS, PLAN_COLUMNS, Group, Plan, ReadModel, ShopReads
from telegram_backend.staff import require_staff

Step = Literal["messages", "upi", "plan", "proofs", "review"]
MessageKey = Literal["welcome", "short_info", "approved", "rejected"]
MESSAGE_KEYS = ("welcome", "short_info", "approved", "rejected")
JOINED = ("administrator", "member", "restricted")
ChatNumber = Annotated[int, Field(ge=-10**15, le=10**15)]
GroupTitle = Annotated[str, StringConstraints(max_length=128, pattern=r"^[^\x00]*$")]
MessageBody = Annotated[str, StringConstraints(max_length=3500, pattern=r"^[^\x00]*$")]


class WriteModel(ReadModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StepChange(WriteModel):
    step: Step


class GroupName(WriteModel):
    title: GroupTitle


class GroupInput(GroupName):
    chat_id: ChatNumber

    @field_validator("chat_id")
    @classmethod
    def nonzero_chat(cls, value: int) -> int:
        if value == 0:
            raise ValueError("Group ID must be nonzero.")
        return value


class PlanInput(WriteModel):
    name: Annotated[str, StringConstraints(max_length=80, pattern=r"^[^\x00]*$")]
    description: Annotated[str, StringConstraints(max_length=2000, pattern=r"^[^\x00]*$")]
    price_inr: Annotated[int, Field(ge=0, le=100_000_000)]
    group_chat_id: ChatNumber
    group_title: GroupTitle
    is_active: bool
    sort_order: Annotated[int, Field(ge=-100_000, le=100_000)]

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a plan name.")
        return value.strip()

    @field_validator("group_chat_id")
    @classmethod
    def nonzero_chat(cls, value: int) -> int:
        return GroupInput.nonzero_chat(value)


class Membership(WriteModel):
    title: Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")] | None = None
    status: Literal["administrator", "member", "restricted", "left", "kicked"]
    keep_rank: bool = False


class GroupInvite(WriteModel):
    url: Annotated[str, StringConstraints(min_length=1, pattern=r"^[^\x00]+$")]
    expires_at: str

    @field_validator("expires_at")
    @classmethod
    def valid_expiry(cls, value: str) -> str:
        if datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("An invite expiry must include a time zone.")
        return value


class ShopStore(ShopReads):
    @contextmanager
    def write(self, actor: int | None = None, *, catalog: bool = False):
        with self.engine.begin() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE"))
            if actor is not None:
                conn.execute(text("LOCK TABLE staff IN SHARE MODE"))
                require_staff(conn, actor)
            if catalog:
                # Plans associate to groups by chat ID without a foreign key.
                # Serialize catalog writes so orphan cleanup cannot race with attachment.
                conn.execute(text("SELECT pg_advisory_xact_lock(498223, 2)"))
            yield conn

    def messages(self) -> dict[str, str]:
        found = {row["key"]: row["body"] for row in self.rows("SELECT key, body FROM messages")}
        return {key: found.get(key, "") for key in MESSAGE_KEYS}

    def save_messages(self, actor: int, bodies: dict[MessageKey, MessageBody]) -> None:
        now = datetime.now(UTC).isoformat()
        with self.write(actor) as conn:
            for key, body in sorted(bodies.items()):
                conn.execute(text("""
                    INSERT INTO messages (key, body, updated_at) VALUES (:key, :body, :now)
                    ON CONFLICT (key) DO UPDATE SET body = excluded.body, updated_at = excluded.updated_at
                """), {"key": key, "body": body, "now": now})
            if "welcome" in bodies or "short_info" in bodies:
                conn.execute(text("""
                    UPDATE settings SET welcome_message = COALESCE(:welcome, welcome_message),
                                        short_info = COALESCE(:short_info, short_info)
                    WHERE id = 1
                """), {"welcome": bodies.get("welcome"), "short_info": bodies.get("short_info")})

    def set_step(self, actor: int, step: Step) -> None:
        with self.write(actor) as conn:
            conn.execute(text("""
                UPDATE settings SET onboarding_step = :step, onboarding_complete = 0 WHERE id = 1
            """), {"step": step})

    def open_shop(self, actor: int) -> Step | None:
        with self.write(actor, catalog=True) as conn:
            conn.execute(text("SELECT id FROM settings WHERE id = 1 FOR UPDATE"))
            bodies = {key: body for key, body in conn.execute(text("SELECT key, body FROM messages"))}
            gap = None
            if not all(bodies.get(key, "").strip() for key in ("welcome", "short_info")):
                gap = "messages"
            elif not any(upi_id.strip() for upi_id in conn.execute(
                text("SELECT upi_id FROM upi_accounts WHERE is_active <> 0")
            ).scalars()):
                gap = "upi"
            elif not conn.scalar(text("""
                SELECT EXISTS (SELECT 1 FROM plans WHERE is_active <> 0
                    AND group_chat_id NOT IN (-1000000000000, -1000000000001))
            """)):
                gap = "plan"
            conn.execute(text("""
                UPDATE settings SET onboarding_step = :step, onboarding_complete = :complete WHERE id = 1
            """), {"step": gap or "done", "complete": int(gap is None)})
            return gap

    def plan(self, plan_id: int) -> Plan | None:
        rows = self.rows(f"SELECT {PLAN_COLUMNS} FROM plans WHERE id = :id", id=plan_id)
        return Plan.model_validate(rows[0]) if rows else None

    def save_plan(self, actor: int, data: PlanInput, plan_id: int | None = None) -> Plan:
        now = datetime.now(UTC).isoformat()
        params = data.model_dump()
        params.update(id=plan_id, now=now, is_active=int(data.is_active))
        try:
            with self.write(actor, catalog=True) as conn:
                self.upsert_group(conn, data.group_chat_id, data.group_title, now)
                if plan_id is None:
                    query = """
                        INSERT INTO plans (name, description, price_inr, group_chat_id,
                                           is_active, sort_order, created_at, updated_at)
                        VALUES (:name, :description, :price_inr, :group_chat_id,
                                :is_active, :sort_order, :now, :now)
                    """
                else:
                    query = """
                        UPDATE plans SET name = :name, description = :description, price_inr = :price_inr,
                            group_chat_id = :group_chat_id, is_active = :is_active,
                            sort_order = :sort_order, updated_at = :now WHERE id = :id
                    """
                row = conn.execute(text(f"{query} RETURNING {PLAN_COLUMNS}"), params).mappings().one_or_none()
                if row is None:
                    raise HTTPException(404, "Plan not found.")
                return Plan.model_validate(row)
        except IntegrityError as error:
            if error.orig.sqlstate == "23505":
                raise HTTPException(409, f"A plan named {data.name} already exists.") from error
            raise

    def delete_plan(self, actor: int, plan_id: int) -> str:
        try:
            with self.write(actor, catalog=True) as conn:
                row = conn.execute(text("""
                    SELECT name, group_chat_id FROM plans WHERE id = :id FOR UPDATE
                """), {"id": plan_id}).mappings().one_or_none()
                if row is None:
                    raise HTTPException(404, "Plan not found.")
                name, chat_id = row["name"], row["group_chat_id"]
                if conn.scalar(text("SELECT EXISTS (SELECT 1 FROM purchases WHERE plan_id = :id)"), {"id": plan_id}):
                    raise HTTPException(409, f"{name} has a payment, so it cannot be deleted. Turn off Active to hide it.")
                conn.execute(text("DELETE FROM plans WHERE id = :id"), {"id": plan_id})
                conn.execute(text("""
                    DELETE FROM groups WHERE chat_id = :chat
                        AND (bot_status IS NULL OR bot_status NOT IN ('administrator', 'member', 'restricted'))
                        AND NOT EXISTS (SELECT 1 FROM plans WHERE group_chat_id = :chat)
                """), {"chat": chat_id})
                return name
        except IntegrityError as error:
            self.handle_group_reference(error)

    @staticmethod
    def upsert_group(conn, chat_id: int, title: str, now: str) -> Group:
        row = conn.execute(text(f"""
            INSERT INTO groups (chat_id, title, created_at, updated_at)
            VALUES (:chat, :title, :now, :now)
            ON CONFLICT (chat_id) DO UPDATE SET title = excluded.title, updated_at = excluded.updated_at
            RETURNING {GROUP_COLUMNS}
        """), {"chat": chat_id, "title": title, "now": now}).mappings().one()
        return Group.model_validate(row)

    def save_group(self, actor: int, group: GroupInput) -> Group:
        with self.write(actor, catalog=True) as conn:
            return self.upsert_group(conn, group.chat_id, group.title.strip(), datetime.now(UTC).isoformat())

    def rename_group(self, actor: int, group_id: int, title: str) -> None:
        with self.write(actor, catalog=True) as conn:
            result = conn.execute(text("UPDATE groups SET title = :title, updated_at = :now WHERE id = :id"),
                                  {"title": title.strip(), "now": datetime.now(UTC).isoformat(), "id": group_id})
            if result.rowcount != 1:
                raise HTTPException(404, "Group not found.")

    def delete_group(self, actor: int, group_id: int) -> None:
        try:
            with self.write(actor, catalog=True) as conn:
                group = conn.execute(text("SELECT chat_id, bot_status FROM groups WHERE id = :id FOR UPDATE"),
                                     {"id": group_id}).mappings().one_or_none()
                if group is None:
                    raise HTTPException(404, "Group not found.")
                if group["bot_status"] in JOINED:
                    raise HTTPException(409, "The bot is still in this group.")
                if conn.scalar(text("SELECT EXISTS (SELECT 1 FROM plans WHERE group_chat_id = :chat)"),
                               {"chat": group["chat_id"]}):
                    raise HTTPException(409, "A plan still uses this group.")
                conn.execute(text("DELETE FROM groups WHERE id = :id"), {"id": group_id})
        except IntegrityError as error:
            self.handle_group_reference(error)

    @staticmethod
    def handle_group_reference(error: IntegrityError):
        if error.orig.sqlstate == "23503":
            raise HTTPException(409, "This group is still referenced and cannot be deleted.") from error
        raise error

    def note_membership(self, chat_id: int, data: Membership) -> None:
        with self.write(catalog=True) as conn:
            conn.execute(text("""
                INSERT INTO groups (chat_id, title, bot_status, created_at, updated_at)
                VALUES (:chat, :title, :status, :now, :now)
                ON CONFLICT (chat_id) DO UPDATE SET
                    title = COALESCE(NULLIF(excluded.title, ''), groups.title),
                    bot_status = CASE WHEN :keep AND excluded.bot_status = 'member'
                        AND groups.bot_status IN ('administrator', 'restricted')
                        THEN groups.bot_status ELSE excluded.bot_status END,
                    updated_at = excluded.updated_at
            """), {"chat": chat_id, "title": (data.title or "").strip(), "status": data.status,
                   "keep": data.keep_rank, "now": datetime.now(UTC).isoformat()})

    def record_invite(self, chat_id: int, data: GroupInvite) -> None:
        now = datetime.now(UTC).isoformat()
        with self.write(catalog=True) as conn:
            conn.execute(text("""
                INSERT INTO groups (chat_id, title, last_invite_link, last_invite_expires_at, created_at, updated_at)
                VALUES (:chat, '', :url, :expires, :now, :now)
                ON CONFLICT (chat_id) DO UPDATE SET last_invite_link = excluded.last_invite_link,
                    last_invite_expires_at = excluded.last_invite_expires_at, updated_at = excluded.updated_at
            """), {"chat": chat_id, "url": data.url, "expires": data.expires_at, "now": now})
