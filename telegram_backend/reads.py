"""Read models and queries owned by the backend API."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import Engine, text


class ReadModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class ShopConfig(ReadModel):
    welcome_message: str = ""
    short_info: str = ""
    upi_id: str = ""
    upi_qr_path: str | None = None
    onboarding_complete: bool = False
    onboarding_step: Literal["messages", "upi", "plan", "proofs", "review", "done"] = "messages"

    @field_validator("onboarding_step", mode="before")
    @classmethod
    def normalize_step(cls, value: str | None) -> str:
        if value in {"upi", "plan", "proofs", "review", "done"}:
            return value
        return "messages"


class Plan(ReadModel):
    id: int
    name: str
    description: str
    price_inr: int
    group_chat_id: int | None
    is_active: bool
    sort_order: int

    @field_validator("is_active", mode="before")
    @classmethod
    def normalize_active(cls, value: int) -> bool:
        return bool(value)


class Group(ReadModel):
    id: int
    chat_id: int
    title: str
    last_invite_link: str | None
    last_invite_expires_at: str | None
    bot_status: str | None


class StaffIdentity(ReadModel):
    id: int
    username: str
    created_at: str


PLAN_COLUMNS = "id, name, description, price_inr, group_chat_id, is_active, sort_order"
GROUP_COLUMNS = "id, chat_id, title, last_invite_link, last_invite_expires_at, bot_status"


class ShopReads:
    def __init__(self, engine: Engine):
        self.engine = engine

    def rows(self, query: str, **params):
        with self.engine.connect() as connection:
            result = connection.execute(text(query), params)
            return result.mappings().all()

    def config(self) -> ShopConfig:
        rows = self.rows("""
            SELECT welcome_message, short_info, upi_id, upi_qr_path,
                   onboarding_complete <> 0 AS onboarding_complete, onboarding_step
            FROM settings WHERE id = 1
        """)
        return ShopConfig.model_validate(rows[0]) if rows else ShopConfig()

    def plans(self) -> list[Plan]:
        rows = self.rows(f"SELECT {PLAN_COLUMNS} FROM plans ORDER BY sort_order, id")
        return [Plan.model_validate(row) for row in rows]

    def groups(self, joined: bool) -> list[Group]:
        condition = "WHERE bot_status IN ('administrator', 'member', 'restricted')" if joined else ""
        rows = self.rows(f"SELECT {GROUP_COLUMNS} FROM groups {condition} ORDER BY title, chat_id")
        return [Group.model_validate(row) for row in rows]

    def group_by_chat_id(self, chat_id: int) -> Group | None:
        rows = self.rows(f"SELECT {GROUP_COLUMNS} FROM groups WHERE chat_id = :chat_id", chat_id=chat_id)
        return Group.model_validate(rows[0]) if rows else None

    def ready(self) -> bool:
        return [row["version_num"] for row in self.rows("SELECT version_num FROM alembic_version")] == ["0005"]
