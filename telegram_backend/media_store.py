"""Private S3 media shared with the admin panel."""

import logging
import os
import re
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)
REFERENCE = re.compile(r"s3:((?:qr|proofs|screenshots)/[a-zA-Z0-9_-]+\.(?:png|jpe?g|gif|webp))")
MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
}


class StorageError(Exception):
    """Media could not be accessed in object storage."""


@lru_cache
def _storage():
    names = ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY")
    endpoint, bucket, access_key, secret_key = (os.getenv(name, "").strip() for name in names)
    if not all((endpoint, bucket, access_key, secret_key)):
        raise StorageError("Configure " + ", ".join(names))
    client = boto3.client(
        "s3", endpoint_url=endpoint, region_name=os.getenv("S3_REGION", "").strip() or "us-east-1",
        aws_access_key_id=access_key, aws_secret_access_key=secret_key,
        config=Config(s3={"addressing_style": "path"}, connect_timeout=3, read_timeout=10,
                      retries={"total_max_attempts": 2}, request_checksum_calculation="when_required",
                      response_checksum_validation="when_required"),
    )
    return client, bucket


def check_storage() -> None:
    try:
        client, bucket = _storage()
        client.head_bucket(Bucket=bucket)
    except (BotoCoreError, ClientError, ValueError) as exc:
        raise StorageError("Media storage unavailable") from exc


def store_image(folder: str, data: bytes, suffix: str) -> str:
    key = f"{folder}/{uuid4().hex}{suffix}"
    if not REFERENCE.fullmatch(f"s3:{key}"):
        raise StorageError("Unsupported object key")
    try:
        client, bucket = _storage()
        client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=MEDIA_TYPES[suffix])
    except (BotoCoreError, ClientError, ValueError) as exc:
        raise StorageError("Could not store image") from exc
    return f"s3:{key}"


def delete_image(stored: str) -> None:
    match = REFERENCE.fullmatch(stored)
    if match:
        try:
            client, bucket = _storage()
            client.delete_object(Bucket=bucket, Key=match[1])
        except (StorageError, BotoCoreError, ClientError, ValueError):
            logger.warning("Could not delete unreferenced media %s", stored, exc_info=True)



MAX_PANEL_IMAGE_BYTES = 5 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 20 * 1024 * 1024


def image_suffix(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    raise ValueError("Upload a PNG, JPEG, GIF, or WebP image.")


def legacy_file(reference: str, folder: str) -> Path:
    relative = Path(reference.strip().replace("\\", "/"))
    if ".." in relative.parts or (PureWindowsPath(reference).drive and not relative.is_absolute()):
        raise FileNotFoundError("Invalid legacy reference")
    root = Path(os.getenv("FILES_ROOT") or ".").resolve()
    data_dir = (root / (os.getenv("DATA_DIR") or "data")).resolve()
    parent = data_dir / folder
    if parent.resolve() != parent:
        raise FileNotFoundError("Invalid legacy directory")
    candidates = (root / relative, data_dir / relative, parent / relative)
    for candidate in candidates:
        path = candidate.resolve()
        if path.is_relative_to(parent) and path.is_file():
            return path
    raise FileNotFoundError("Legacy image missing")


def read_image(reference: str, folder: str) -> tuple[str, bytes, str]:
    if not reference.startswith("s3:"):
        path = legacy_file(reference, folder)
        with path.open("rb") as stream:
            data = stream.read(MAX_SCREENSHOT_BYTES + 1)
        name = path.name
    else:
        match = REFERENCE.fullmatch(reference)
        if not match or not match[1].startswith(f"{folder}/"):
            raise FileNotFoundError("Invalid object reference")
        try:
            client, bucket = _storage()
            with client.get_object(Bucket=bucket, Key=match[1])["Body"] as stream:
                data = stream.read(MAX_SCREENSHOT_BYTES + 1)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}:
                raise FileNotFoundError("Image object missing") from exc
            raise StorageError("Could not read image") from exc
        except (BotoCoreError, OSError, ValueError) as exc:
            raise StorageError("Could not read image") from exc
        name = Path(match[1]).name
    if len(data) > MAX_SCREENSHOT_BYTES:
        raise StorageError("Stored image exceeds retrieval limit")
    return name, data, MEDIA_TYPES[image_suffix(data)]
