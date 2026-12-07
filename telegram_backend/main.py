"""Private shop API."""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hmac import compare_digest
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from pydantic import Field

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError, TimeoutError
from starlette.concurrency import run_in_threadpool

from telegram_backend.reads import Group, Plan, ReadModel, ShopConfig, StaffIdentity
from telegram_backend.shop import (
    GroupInput, GroupInvite, GroupName, Membership, MessageBody, MessageKey, PlanInput, Step, StepChange, WriteModel,
)
from telegram_backend.media import Folder, MediaStore, Proof, UpiAccount, UpiInput, UpiUsage
from telegram_backend.media_store import (
    MAX_PANEL_IMAGE_BYTES, MAX_SCREENSHOT_BYTES, MEDIA_TYPES, StorageError, check_storage, image_suffix, read_image, store_image,
)
from telegram_backend.staff import StaffStore, require_staff
from telegram_backend.support import SupportStore
from telegram_backend.payment_review import PaymentStore


def database_engine():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url.startswith(("postgresql://", "postgresql+psycopg://")):
        raise RuntimeError("DATABASE_URL must point to PostgreSQL.")
    size = int(os.environ.get("BACKEND_DB_POOL_SIZE", "5"))
    if not 1 <= size <= 20:
        raise RuntimeError("BACKEND_DB_POOL_SIZE must be between 1 and 20.")
    return create_engine(
        url.replace("postgresql://", "postgresql+psycopg://", 1),
        pool_size=size,
        max_overflow=0,
        pool_timeout=0.5,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": 2,
            "options": "-c default_transaction_read_only=on -c statement_timeout=1000 -c search_path=public",
        },
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    bot = os.environ.get("BOT_API_TOKEN", "")
    panel = os.environ.get("PANEL_API_TOKEN", "")
    if bot == panel or any(
        len(token) < 32 or any(not "!" <= ch <= "~" for ch in token)
        for token in (bot, panel)
    ):
        raise RuntimeError("Configure distinct BOT_API_TOKEN and PANEL_API_TOKEN values of at least 32 ASCII characters.")
    engine = database_engine()
    app.state.reads = MediaStore(engine)
    app.state.support = SupportStore(engine)
    app.state.payments = PaymentStore(engine)
    app.state.staff = StaffStore(engine)
    app.state.tokens = {"bot": bot.encode(), "panel": panel.encode()}
    try:
        yield
    finally:
        engine.dispose()


app = FastAPI(
    title="Telegram Backend", version="1.0.0", lifespan=lifespan,
    openapi_url=None, docs_url=None, redoc_url=None,
)
bearer = HTTPBearer(auto_error=False)


async def service(
    request: Request, auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> str:
    if auth is not None:
        token = auth.credentials.encode()
        for name, expected in request.app.state.tokens.items():
            if compare_digest(token, expected):
                return name
    raise HTTPException(401, "Invalid service credential", headers={"WWW-Authenticate": "Bearer"})


async def panel_service(name: Annotated[str, Depends(service)]) -> None:
    if name != "panel":
        raise HTTPException(403, "Panel service required")


async def bot_service(name: Annotated[str, Depends(service)]) -> None:
    if name != "bot":
        raise HTTPException(403, "Bot service required")


async def reads(request: Request) -> MediaStore:
    return request.app.state.reads


async def staff_store(request: Request) -> StaffStore:
    return request.app.state.staff


Staff = Annotated[StaffStore, Depends(staff_store)]
Store = Annotated[MediaStore, Depends(reads)]
ChatId = Annotated[int, Path(ge=-(2**63), le=2**63 - 1)]
RecordId = Annotated[int, Path(ge=1, le=2**31 - 1)]
api = APIRouter(prefix="/v1", dependencies=[Depends(service)])
staff_api = APIRouter(prefix="/staff", dependencies=[Depends(panel_service)])
ActorId = Annotated[int, Header(alias="X-Staff-Id", ge=1, le=2**31 - 1)]


class Credentials(ReadModel):
    username: str
    password: str


class PasswordChange(ReadModel):
    current_password: str
    new_password: str | None


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, error: RequestValidationError):
    if request.url.path == "/v1/staff" or request.url.path.startswith("/v1/staff/"):
        return JSONResponse({"detail": "Invalid staff request."}, status_code=422)
    return await request_validation_exception_handler(request, error)


@app.middleware("http")
async def no_cache(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(DBAPIError)
@app.exception_handler(TimeoutError)
async def unavailable(_request: Request, _error: Exception):
    return JSONResponse({"detail": "Database unavailable"}, status_code=503)


@app.get("/health/live")
async def live():
    return {"status": "ok"}


@app.get("/health/ready")
@api.get("/ready")
def ready(store: Store, name: Annotated[str, Depends(service)]):
    if not store.ready():
        raise HTTPException(503, "Database schema unavailable")
    try:
        check_storage()
    except StorageError as error:
        raise HTTPException(503, "Media storage unavailable") from error
    return {"status": "ok", "apiVersion": 1, "service": name}


@api.get("/openapi.json", include_in_schema=False)
async def openapi():
    return app.openapi()


@api.get("/shop/config")
def shop_config(store: Store) -> ShopConfig:
    return store.config()


@api.get("/shop/messages")
def list_messages(store: Store) -> dict[str, str]:
    return store.messages()


@api.patch("/shop/messages", status_code=204, dependencies=[Depends(panel_service)])
def save_messages(store: Store, actor: ActorId, bodies: dict[MessageKey, MessageBody]) -> None:
    store.save_messages(actor, bodies)


@api.patch("/shop/config", status_code=204, dependencies=[Depends(panel_service)])
def set_onboarding_step(store: Store, actor: ActorId, data: StepChange) -> None:
    store.set_step(actor, data.step)


@api.post("/shop/config/open", dependencies=[Depends(panel_service)])
def open_shop(store: Store, actor: ActorId) -> Step | None:
    return store.open_shop(actor)


@api.get("/plans")
def list_plans(store: Store) -> list[Plan]:
    return store.plans()


@api.get("/plans/{plan_id}", dependencies=[Depends(panel_service)])
def get_plan(store: Store, plan_id: RecordId) -> Plan | None:
    return store.plan(plan_id)


@api.post("/plans", status_code=201, dependencies=[Depends(panel_service)])
def create_plan(store: Store, actor: ActorId, data: PlanInput) -> Plan:
    return store.save_plan(actor, data)


@api.put("/plans/{plan_id}", dependencies=[Depends(panel_service)])
def update_plan(store: Store, actor: ActorId, plan_id: RecordId, data: PlanInput) -> Plan:
    return store.save_plan(actor, data, plan_id)


@api.delete("/plans/{plan_id}", dependencies=[Depends(panel_service)])
def delete_plan(store: Store, actor: ActorId, plan_id: RecordId) -> str:
    return store.delete_plan(actor, plan_id)


@api.get("/groups", dependencies=[Depends(panel_service)])
def list_groups(store: Store, joined: bool = False) -> list[Group]:
    return store.groups(joined)


@api.get("/groups/by-chat-id/{chat_id}", dependencies=[Depends(panel_service)])
def get_group(store: Store, chat_id: ChatId) -> Group | None:
    return store.group_by_chat_id(chat_id)


@api.post("/groups", dependencies=[Depends(panel_service)])
def save_group(store: Store, actor: ActorId, data: GroupInput) -> Group:
    return store.save_group(actor, data)


@api.patch("/groups/{group_id}", status_code=204, dependencies=[Depends(panel_service)])
def rename_group(store: Store, actor: ActorId, group_id: RecordId, data: GroupName) -> None:
    store.rename_group(actor, group_id, data.title)


@api.delete("/groups/{group_id}", status_code=204, dependencies=[Depends(panel_service)])
def delete_group(store: Store, actor: ActorId, group_id: RecordId) -> None:
    store.delete_group(actor, group_id)


@api.put("/groups/by-chat-id/{chat_id}/membership", status_code=204, dependencies=[Depends(bot_service)])
def note_membership(store: Store, chat_id: ChatId, data: Membership) -> None:
    store.note_membership(chat_id, data)


@api.put("/groups/by-chat-id/{chat_id}/invite", status_code=204, dependencies=[Depends(bot_service)])
def record_invite(store: Store, chat_id: ChatId, data: GroupInvite) -> None:
    store.record_invite(chat_id, data)


@staff_api.get("/count")
def count_staff(store: Staff) -> int:
    return store.count()


@staff_api.post("/login")
def login(store: Staff, credentials: Credentials) -> StaffIdentity | None:
    return store.login(credentials.username, credentials.password)


@staff_api.post("/bootstrap", status_code=201)
def bootstrap_staff(store: Staff, credentials: Credentials) -> StaffIdentity:
    return store.create(credentials.username, credentials.password)


@staff_api.get("")
def list_staff(store: Staff, actor: ActorId) -> list[StaffIdentity]:
    return store.list(actor)


@staff_api.post("", status_code=201)
def create_staff(store: Staff, actor: ActorId, credentials: Credentials) -> StaffIdentity:
    return store.create(credentials.username, credentials.password, actor)


@staff_api.post("/password")
def change_password(store: Staff, actor: ActorId, passwords: PasswordChange) -> bool:
    return store.change_password(actor, passwords.current_password, passwords.new_password)


@staff_api.get("/{staff_id}")
def get_staff(store: Staff, staff_id: RecordId) -> StaffIdentity | None:
    return store.by_id(staff_id)


@staff_api.delete("/{staff_id}", status_code=204)
def delete_staff(store: Staff, actor: ActorId, staff_id: RecordId) -> None:
    store.delete(actor, staff_id)


@api.get("/upi", dependencies=[Depends(panel_service)])
def upi_accounts(store: Store) -> list[UpiAccount]:
    return store.accounts()


@api.get("/upi/usage", dependencies=[Depends(panel_service)])
def upi_usage(store: Store) -> list[UpiUsage]:
    return store.usage()


@api.get("/upi/{account_id}", dependencies=[Depends(panel_service)])
def upi_account(store: Store, account_id: RecordId) -> UpiAccount | None:
    return store.account(account_id)


@api.post("/upi", status_code=201, dependencies=[Depends(panel_service)])
def create_upi(store: Store, actor: ActorId, data: UpiInput) -> UpiAccount:
    return store.save_account(actor, data)


@api.put("/upi/{account_id}", dependencies=[Depends(panel_service)])
def update_upi(store: Store, actor: ActorId, account_id: RecordId, data: UpiInput) -> UpiAccount:
    return store.save_account(actor, data, account_id)


@api.delete("/upi/{account_id}/qr", status_code=204, dependencies=[Depends(panel_service)])
def clear_upi_qr(store: Store, actor: ActorId, account_id: RecordId) -> None:
    store.clear_qr(actor, account_id)


@api.delete("/upi/{account_id}", dependencies=[Depends(panel_service)])
def delete_upi(store: Store, actor: ActorId, account_id: RecordId) -> UpiAccount:
    return store.delete_account(actor, account_id)


@api.get("/proofs")
def list_proofs(store: Store) -> list[Proof]:
    return store.proofs()


@api.patch("/proofs/{proof_id}", status_code=204, dependencies=[Depends(panel_service)])
def move_proof(store: Store, actor: ActorId, proof_id: RecordId, direction: Literal["-1", "1"]) -> None:
    store.change_proof(actor, proof_id, int(direction))


@api.delete("/proofs/{proof_id}", status_code=204, dependencies=[Depends(panel_service)])
def delete_proof(store: Store, actor: ActorId, proof_id: RecordId) -> None:
    store.change_proof(actor, proof_id, None)


async def image_upload(request: Request, limit: int) -> tuple[bytes, str]:
    content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type not in {*MEDIA_TYPES.values(), "application/octet-stream"}:
        raise HTTPException(415, "Upload a PNG, JPEG, GIF, or WebP image.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, f"Image must be no larger than {limit // (1024 * 1024)} MB.")
        data.extend(chunk)
    image = bytes(data)
    try:
        suffix = image_suffix(image)
    except ValueError as exc:
        raise HTTPException(415, str(exc)) from exc
    if content_type not in {MEDIA_TYPES[suffix], "application/octet-stream"}:
        raise HTTPException(415, "Image content does not match its declared type.")
    return image, suffix


@app.exception_handler(StorageError)
async def storage_unavailable(_request: Request, _error: StorageError):
    return JSONResponse({"detail": "Image storage unavailable."}, status_code=503)


@api.post("/media/qr", status_code=201, dependencies=[Depends(panel_service)])
async def upload_qr(request: Request, store: Store, actor: ActorId) -> str:
    data, suffix = await image_upload(request, MAX_PANEL_IMAGE_BYTES)

    def save():
        with store.engine.connect() as conn:
            require_staff(conn, actor)
        return store_image("qr", data, suffix)

    return await run_in_threadpool(save)


@api.post("/media/proofs", status_code=201, dependencies=[Depends(panel_service)])
async def upload_proof(request: Request, store: Store, actor: ActorId) -> Proof:
    data, suffix = await image_upload(request, MAX_PANEL_IMAGE_BYTES)
    return await run_in_threadpool(store.add_proof, actor, data, suffix)


@api.put("/media/screenshots/{purchase_id}", status_code=204, dependencies=[Depends(bot_service)])
async def upload_screenshot(
    request: Request, store: Store, purchase_id: RecordId,
    file_id: Annotated[str, Header(alias="X-Telegram-File-Id", min_length=1, max_length=1024)],
) -> None:
    data, suffix = await image_upload(request, MAX_SCREENSHOT_BYTES)

    def save():
        ref = store_image("screenshots", data, suffix)
        store.attach_screenshot(purchase_id, file_id, ref)

    await run_in_threadpool(save)


@api.get("/media/{folder}")
@api.head("/media/{folder}", include_in_schema=False)
def download_image(
    request: Request, store: Store, folder: Folder,
    reference: Annotated[str, Query(min_length=1, max_length=4096, pattern=r"^[^\x00]+$")],
    caller: Annotated[str, Depends(service)],
) -> Response:
    if folder == "screenshots" and caller != "panel":
        raise HTTPException(403, "Panel service required")
    if not store.referenced(folder, reference, active_proofs=caller == "bot"):
        raise HTTPException(404, "Image not found.")
    try:
        name, data, content_type = read_image(reference, folder)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Image not found.") from None
    except OSError as exc:
        raise StorageError("Legacy image unavailable") from exc
    return Response(
        b"" if request.method == "HEAD" else data,
        media_type=content_type,
        headers={
            "Content-Length": str(len(data)),
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(name, safe='')}",
            "X-Content-Type-Options": "nosniff",
        },
    )



# Telegram user IDs come from the authenticated bot service. Owner routes use
# the same ID in the SQL predicate. Staff routes additionally verify the actor.
async def support_store(request: Request) -> SupportStore:
    return request.app.state.support


Support = Annotated[SupportStore, Depends(support_store)]
TelegramUserId = Annotated[int, Path(ge=1, le=2**53 - 1)]
JobId = Annotated[int, Path(ge=1, le=2**63 - 1)]


def require_telegram_reviewer(telegram: int) -> int:
    reviewers = {int(item.strip()) for item in os.getenv("ADMIN_USER_IDS", "").split(",")
                 if item.strip().isascii() and item.strip().isdigit()}
    if telegram not in reviewers:
        raise HTTPException(403, "An authorized Telegram reviewer is required.")
    return telegram


def support_actor(
    caller: Annotated[str, Depends(service)], store: Support,
    staff: Annotated[int | None, Header(alias="X-Staff-Id", ge=1, le=2**31 - 1)] = None,
    telegram: Annotated[int | None, Header(alias="X-Telegram-Admin-Id", ge=1, le=2**53 - 1)] = None,
) -> int | None:
    if caller == "panel" and staff is not None:
        with store.engine.connect() as conn:
            require_staff(conn, staff)
        return staff
    if caller == "bot" and telegram is not None:
        require_telegram_reviewer(telegram)
        return None
    raise HTTPException(403, "An authorized support staff actor is required.")


SupportActor = Annotated[int | None, Depends(support_actor)]
support_api = APIRouter(prefix="/support")
owner_api = APIRouter(prefix="/users/{user_id}", dependencies=[Depends(bot_service)])
delivery_api = APIRouter(prefix="/delivery", dependencies=[Depends(bot_service)])


class SupportCategoryInput(WriteModel):
    name: str
    is_active: bool = True


class SupportDays(WriteModel):
    days: Annotated[int, Field(ge=0, le=90)]


class SupportUser(WriteModel):
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None


class SupportDraft(WriteModel):
    category_id: Annotated[int, Field(ge=1, le=2**31 - 1)]


class SupportBody(WriteModel):
    message: str


class SupportCreate(SupportDraft, SupportBody):
    pass


class SupportReply(SupportBody):
    staff_label: str | None = None


class NotificationMapping(WriteModel):
    chat_id: int
    message_id: int


class DeliveryLease(WriteModel):
    lease_token: Annotated[UUID, Field(strict=False)]


class DeliveryFailure(DeliveryLease):
    outcome: Literal["retry", "permanent", "ambiguous"]
    retry_after: Annotated[int, Field(ge=0, le=3600)] = 0


@support_api.get("/categories")
def support_categories(store: Support, caller: Annotated[str, Depends(service)]):
    return store.categories(caller == "bot")


@support_api.post("/categories", dependencies=[Depends(panel_service)])
def create_support_category(store: Support, actor: ActorId, data: SupportCategoryInput):
    return store.save_category(actor, data.name, data.is_active)


@support_api.put("/categories/{category_id}", dependencies=[Depends(panel_service)])
def update_support_category(store: Support, actor: ActorId, category_id: RecordId, data: SupportCategoryInput):
    return store.save_category(actor, data.name, data.is_active, category_id)


@support_api.delete("/categories/{category_id}", status_code=204, dependencies=[Depends(panel_service)])
def delete_support_category(store: Support, actor: ActorId, category_id: RecordId):
    store.delete_category(actor, category_id)


@support_api.get("/inactivity", dependencies=[Depends(panel_service)])
def inactivity(store: Support):
    return store.auto_close_days()


@support_api.put("/inactivity", status_code=204, dependencies=[Depends(panel_service)])
def set_inactivity(store: Support, actor: ActorId, data: SupportDays):
    store.set_auto_close_days(actor, data.days)


@support_api.get("/tickets")
def support_tickets(store: Support, _actor: SupportActor, status: Literal["open", "closed", "all"] = "open",
                    limit: Annotated[int, Query(ge=1, le=200)] = 100):
    return store.tickets(status, limit)


@support_api.get("/tickets/count")
def support_ticket_count(store: Support, _actor: SupportActor):
    return store.count_open()


@support_api.get("/tickets/{ticket_id}")
def support_ticket(store: Support, _actor: SupportActor, ticket_id: RecordId):
    return store.ticket(ticket_id)


@support_api.get("/tickets/{ticket_id}/buyer")
def support_buyer(store: Support, _actor: SupportActor, ticket_id: RecordId):
    return store.buyer(ticket_id)


@support_api.get("/tickets/{ticket_id}/messages")
def support_messages(store: Support, _actor: SupportActor, ticket_id: RecordId):
    return store.messages(ticket_id)


@support_api.post("/tickets/{ticket_id}/reply")
def reply_to_ticket(store: Support, actor: SupportActor, ticket_id: RecordId, data: SupportReply):
    return store.add_message(ticket_id, data.message, actor=actor, label=data.staff_label)


@support_api.post("/tickets/{ticket_id}/close")
def close_support_ticket(store: Support, actor: SupportActor, ticket_id: RecordId):
    return store.close_ticket(ticket_id, actor)


@support_api.post("/tickets/{ticket_id}/notification", status_code=204, dependencies=[Depends(bot_service)])
def map_support_notification(store: Support, ticket_id: RecordId, data: NotificationMapping):
    store.map_notification(ticket_id, data.chat_id, data.message_id)


@support_api.get("/notification", dependencies=[Depends(bot_service)])
def support_notification(store: Support, chat_id: int, message_id: int):
    return store.notification(chat_id, message_id)


@owner_api.put("/identity", status_code=204)
def upsert_support_user(store: Support, user_id: TelegramUserId, data: SupportUser):
    store.upsert_support_user(user_id, data.model_dump())


@owner_api.get("/draft")
def support_draft(store: Support, user_id: TelegramUserId):
    return store.draft(user_id)


@owner_api.put("/draft")
def set_support_draft(store: Support, user_id: TelegramUserId, data: SupportDraft):
    return store.set_draft(user_id, data.category_id)


@owner_api.delete("/draft", status_code=204)
def clear_support_draft(store: Support, user_id: TelegramUserId):
    store.clear_draft(user_id)


@owner_api.get("/open")
def open_support_ticket(store: Support, user_id: TelegramUserId):
    return store.open_ticket(user_id)


@owner_api.post("/tickets")
def create_support_ticket(store: Support, user_id: TelegramUserId, data: SupportCreate):
    return store.create_ticket(user_id, data.category_id, data.message)


@owner_api.post("/tickets/{ticket_id}/messages")
def add_support_message(store: Support, user_id: TelegramUserId, ticket_id: RecordId, data: SupportBody):
    return store.add_message(ticket_id, data.message, user_id=user_id)


@delivery_api.post("/claim")
def claim_delivery(store: Support):
    return store.claim()


@delivery_api.post("/{job_id}/start", status_code=204)
def start_delivery(store: Support, job_id: JobId, data: DeliveryLease):
    store.start_delivery(job_id, data.lease_token)


@delivery_api.post("/{job_id}/ack", status_code=204)
def ack_delivery(store: Support, job_id: JobId, data: DeliveryLease):
    store.acknowledge(job_id, data.lease_token)


@delivery_api.post("/{job_id}/fail", status_code=204)
def fail_delivery(store: Support, job_id: JobId, data: DeliveryFailure):
    store.fail_delivery(job_id, data.lease_token, data.outcome, data.retry_after)


checkout_api = APIRouter(prefix="/checkout/{user_id}", dependencies=[Depends(bot_service)])
payment_api = APIRouter(prefix="/payments", dependencies=[Depends(bot_service)])


async def payment_store(request: Request) -> PaymentStore:
    return request.app.state.payments


def telegram_reviewer(actor: Annotated[int | None, Header(alias="X-Telegram-Admin-Id", ge=1, le=2**53 - 1)] = None) -> int:
    if actor is None:
        raise HTTPException(403, "An authorized Telegram reviewer is required.")
    return require_telegram_reviewer(actor)


Payments = Annotated[PaymentStore, Depends(payment_store)]
Reviewer = Annotated[int, Depends(telegram_reviewer)]
FileId = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"^[^\x00]+$")]


class PaymentScreenshot(WriteModel):
    file_id: FileId


class ScreenshotMapping(NotificationMapping):
    file_id: FileId


class Receipt(WriteModel):
    message_id: Annotated[int, Field(ge=1, le=2**53 - 1)]


class ApprovalAttempt(WriteModel):
    attempt_id: Annotated[UUID, Field(strict=False)]


class InviteFailure(ApprovalAttempt):
    definitive: bool


class InviteCompletion(ApprovalAttempt):
    invite_link: Annotated[str, Field(min_length=1, max_length=512, pattern=r"^https://t\.me/(\+|joinchat/)[A-Za-z0-9_-]+$")]
    expires_at: Annotated[datetime, Field(strict=False)]


@checkout_api.get("/plans")
def checkout_plans(store: Payments, user_id: TelegramUserId):
    return store.buyer_plans(user_id)


@checkout_api.post("/plans/{plan_id}")
def checkout_open(store: Payments, user_id: TelegramUserId, plan_id: RecordId):
    return store.open_checkout(user_id, plan_id)


@checkout_api.get("/screenshot")
def checkout_screenshot_hint(store: Payments, user_id: TelegramUserId):
    return store.screenshot_hint(user_id)


@checkout_api.post("/screenshot")
def checkout_submit_screenshot(store: Payments, user_id: TelegramUserId, data: PaymentScreenshot):
    return store.submit_screenshot(user_id, data.file_id)


@checkout_api.post("/purchases/{purchase_id}/revert")
def checkout_revert(store: Payments, user_id: TelegramUserId, purchase_id: RecordId, data: PaymentScreenshot):
    return store.revert_screenshot(user_id, purchase_id, data.file_id)


@checkout_api.post("/purchases/{purchase_id}/review-message", status_code=204)
def checkout_map_message(store: Payments, user_id: TelegramUserId, purchase_id: RecordId, data: ScreenshotMapping):
    store.add_mapping(purchase_id, data.chat_id, data.message_id, user_id=user_id, file_id=data.file_id)


@checkout_api.put("/purchases/{purchase_id}/receipt", status_code=204)
def checkout_receipt(store: Payments, user_id: TelegramUserId, purchase_id: RecordId, data: Receipt):
    store.receipt(user_id, purchase_id, data.message_id)


@checkout_api.get("/invites")
def checkout_invites(store: Payments, user_id: TelegramUserId):
    return store.buyer_invites(user_id)


@payment_api.get("/pending")
def pending_payments(store: Payments, _actor: Reviewer, limit: Annotated[int, Query(ge=1, le=100)] = 20):
    return store.pending_reviews(limit)


@payment_api.get("/{purchase_id}")
def payment_details(store: Payments, purchase_id: RecordId, _actor: Reviewer):
    return store.payment_bundle(purchase_id)


@payment_api.get("/{purchase_id}/review-messages")
def payment_review_messages(store: Payments, purchase_id: RecordId, _actor: Reviewer):
    return store.admin_messages(purchase_id)


@payment_api.post("/{purchase_id}/review-messages", status_code=204)
def map_payment_review(store: Payments, purchase_id: RecordId, _actor: Reviewer, data: NotificationMapping):
    store.add_mapping(purchase_id, data.chat_id, data.message_id)


@payment_api.post("/{purchase_id}/decision/{action}")
def payment_decision(store: Payments, purchase_id: RecordId, actor: Reviewer, action: Literal["review", "reject"]):
    return store.decide(purchase_id, actor, action)


@payment_api.post("/{purchase_id}/approval/claim")
def claim_payment(store: Payments, purchase_id: RecordId, actor: Reviewer):
    return store.claim_approval(purchase_id, actor)


@payment_api.get("/{purchase_id}/approval")
def inspect_payment_attempt(store: Payments, purchase_id: RecordId, actor: Reviewer):
    return store.approval_attempt(purchase_id, actor)


@payment_api.post("/{purchase_id}/approval/start")
def start_payment_invite(store: Payments, purchase_id: RecordId, actor: Reviewer, data: ApprovalAttempt):
    return store.start_invite(purchase_id, actor, data.attempt_id)


@payment_api.post("/{purchase_id}/approval/fail", status_code=204)
def fail_payment_invite(store: Payments, purchase_id: RecordId, actor: Reviewer, data: InviteFailure):
    store.fail_invite(purchase_id, actor, data.attempt_id, data.definitive)


@payment_api.post("/{purchase_id}/approval/complete")
def complete_payment_invite(store: Payments, purchase_id: RecordId, actor: Reviewer, data: InviteCompletion):
    if data.expires_at.tzinfo is None:
        raise HTTPException(422, "Invite expiry must include its time zone.")
    return store.complete_invite(purchase_id, actor, data.attempt_id, data.invite_link,
                                 data.expires_at.astimezone(UTC).isoformat())


support_api.include_router(owner_api)
support_api.include_router(delivery_api)
api.include_router(support_api)
api.include_router(checkout_api)
api.include_router(payment_api)
api.include_router(staff_api)
app.include_router(api)
