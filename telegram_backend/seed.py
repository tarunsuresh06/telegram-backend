"""Load welcome text, UPI details, proof images, and plans into the database."""

import argparse
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path

from telegram_backend.admin_db import MAX_PROOF_IMAGES, PlanSeed, Repository, Settings
from telegram_backend.config import migration_database_url
from telegram_backend.media_store import StorageError, delete_image, store_image
from telegram_backend.migrate import upgrade_to_head

PLACEHOLDER_GROUP_IDS = {-1000000000000, -1000000000001}


class ContentError(Exception):
    """The content file cannot be loaded."""


@dataclass(frozen=True)
class Content:
    welcome_message: str
    short_info: str
    upi_id: str
    upi_qr_path: str | None
    proofs: tuple[str, ...]
    plans: tuple[PlanSeed, ...]


def load_content(path: Path, root: Path) -> Content:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContentError(f"Could not read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ContentError("The content file must be a JSON object.")
    return parse_content(payload, root)


def parse_content(payload: dict, root: Path) -> Content:
    welcome = _text(payload, "welcome_message")
    short_info = _text(payload, "short_info")
    upi_id = _text(payload, "upi_id")
    qr_path = _optional_file(payload.get("upi_qr_path"), root, "upi_qr_path")
    proofs_raw = payload.get("proofs", [])
    if not isinstance(proofs_raw, list):
        raise ContentError("proofs must be a list of file paths.")
    if len(proofs_raw) > MAX_PROOF_IMAGES:
        raise ContentError(f"At most {MAX_PROOF_IMAGES} proof images are allowed.")
    proofs = tuple(
        _required_file(item, root, "proofs")
        for item in proofs_raw
    )
    plans_raw = payload.get("plans")
    if not isinstance(plans_raw, list):
        raise ContentError("plans must be a list.")
    plans = tuple(_plan(item, index) for index, item in enumerate(plans_raw, start=1))
    names = [plan.name for plan in plans]
    if len(names) != len(set(names)):
        raise ContentError("Plan names must be unique.")
    return Content(welcome, short_info, upi_id, qr_path, proofs, plans)


def apply_content(repository: Repository, content: Content, *, replace: bool, root: Path | None = None) -> None:
    if repository.count_plans() and not replace:
        raise ContentError("The database already has plans. Run again with --replace to update them.")
    if os.getenv("S3_ENDPOINT", "").strip():
        content = _upload_media(content, root or Path.cwd())
    repository.save_settings(
        Settings(
            welcome_message=content.welcome_message,
            short_info=content.short_info,
            upi_id=content.upi_id,
            upi_qr_path=content.upi_qr_path,
        )
    )
    repository.replace_proofs(list(content.proofs))
    repository.import_seed_upi(content.upi_id, content.upi_qr_path, replace=replace)
    repository.import_plans(list(content.plans), replace=replace)
    if _shop_ready(content):
        repository.complete_onboarding()
    else:
        repository.reset_onboarding()


def _upload_media(content: Content, root: Path) -> Content:
    uploaded: list[str] = []

    def upload(value: str, folder: str) -> str:
        path = root / value
        reference = store_image(folder, path.read_bytes(), path.suffix.lower())
        uploaded.append(reference)
        return reference

    try:
        qr = upload(content.upi_qr_path, "qr") if content.upi_qr_path else None
        proofs = tuple(upload(proof, "proofs") for proof in content.proofs)
    except (OSError, StorageError) as exc:
        for reference in uploaded:
            delete_image(reference)
        raise ContentError(f"Could not upload seed media: {exc}") from exc
    return replace(content, upi_qr_path=qr, proofs=proofs)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Load payment content into the bot database.")
    parser.add_argument("--file", help="Path to the content JSON file.")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Update plans that already exist and hide plans removed from the file.",
    )
    parser.add_argument("--db", help="PostgreSQL URL. Defaults to MIGRATION_DATABASE_URL.")
    parser.add_argument("--schema", default="public", help="Schema name. Used by tests.")
    args = parser.parse_args(argv)
    root = Path.cwd()
    path = _content_path(args.file, root)
    if not path.is_file():
        raise SystemExit(f"Content file not found: {path}")
    database_url = args.db if args.db else migration_database_url()
    try:
        content = load_content(path, root)
        repository = Repository(database_url, schema=args.schema)
        upgrade_to_head(database_url, args.schema)
        apply_content(repository, content, replace=args.replace, root=root)
    except ContentError as exc:
        raise SystemExit(str(exc)) from exc
    print(f"Loaded {len(content.plans)} plan(s) into schema {args.schema}")
    for plan in content.plans:
        if plan.group_chat_id in PLACEHOLDER_GROUP_IDS:
            print(
                f"Warning: {plan.name} uses placeholder group id {plan.group_chat_id}. "
                "Set the real group id before approving payments."
            )


def _shop_ready(content: Content) -> bool:
    return bool(
        content.welcome_message.strip()
        and content.short_info.strip()
        and content.upi_id.strip()
        and content.plans
    )


def _content_path(raw: str | None, root: Path) -> Path:
    if raw:
        return root / raw
    custom = root / "seed" / "content.json"
    if custom.is_file():
        return custom
    return root / "seed" / "content.example.json"


def _text(payload: dict, key: str) -> str:
    value = payload.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ContentError(f"{key} must be text.")
    return value


def _optional_file(value, root: Path, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ContentError(f"{label} must be a file path.")
    text = value.strip()
    if not text:
        return None
    _required_file(text, root, label)
    return text


def _required_file(value, root: Path, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContentError(f"{label} must be a file path.")
    text = value.strip()
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = root / candidate
    if not candidate.is_file():
        raise ContentError(f"File not found: {text}")
    return text


def _plan(item, index: int) -> PlanSeed:
    if not isinstance(item, dict):
        raise ContentError(f"Plan {index} must be an object.")
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ContentError(f"Plan {index} needs a name.")
    description = item.get("description", "")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise ContentError(f"Plan {name} description must be text.")
    price = item.get("price_inr")
    if isinstance(price, bool) or not isinstance(price, int) or price < 0:
        raise ContentError(f"Plan {name} needs price_inr as a whole number of rupees.")
    group_chat_id = item.get("group_chat_id")
    if isinstance(group_chat_id, bool) or not isinstance(group_chat_id, int) or group_chat_id == 0:
        raise ContentError(f"Plan {name} needs a group_chat_id.")
    sort_order = item.get("sort_order", index)
    if isinstance(sort_order, bool) or not isinstance(sort_order, int):
        raise ContentError(f"Plan {name} has an invalid sort_order.")
    return PlanSeed(name.strip(), description, price, group_chat_id, sort_order)


if __name__ == "__main__":
    main()
