"""S3-compatible storage helpers for Backblaze B2 / Cloudflare R2 / Supabase."""
import os
import secrets
from pathlib import Path
from typing import Optional

import boto3
from botocore.config import Config

_B2_KEY_ID = os.getenv("B2_KEY_ID", "")
_B2_APP_KEY = os.getenv("B2_APP_KEY", "")
_B2_BUCKET = os.getenv("B2_BUCKET", "")
_B2_ENDPOINT = os.getenv("B2_ENDPOINT", "")
_B2_PUBLIC_BASE = os.getenv("B2_PUBLIC_URL_BASE", "").rstrip("/")


def _client():
    return boto3.client(
        "s3",
        endpoint_url=_B2_ENDPOINT,
        aws_access_key_id=_B2_KEY_ID,
        aws_secret_access_key=_B2_APP_KEY,
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )


def is_configured() -> bool:
    return bool(_B2_KEY_ID and _B2_APP_KEY and _B2_BUCKET and _B2_ENDPOINT)


def _generate_key(original_filename: str) -> str:
    ext = Path(original_filename or "video.mp4").suffix.lower() or ".mp4"
    return f"videos/{secrets.token_hex(16)}{ext}"


def upload_video(file_bytes: bytes, original_filename: str, content_type: str) -> str:
    """Upload to B2 and return the public URL."""
    if not is_configured():
        raise RuntimeError("B2 storage is not configured (missing env vars)")

    key = _generate_key(original_filename)
    client = _client()
    client.put_object(
        Bucket=_B2_BUCKET,
        Key=key,
        Body=file_bytes,
        ContentType=content_type or "video/mp4",
        CacheControl="public, max-age=31536000, immutable",
    )
    return f"{_B2_PUBLIC_BASE}/{key}"


def delete_video(public_url: str) -> bool:
    """Best-effort delete by extracting the key from the public URL."""
    if not is_configured() or not public_url.startswith(_B2_PUBLIC_BASE):
        return False
    key = public_url[len(_B2_PUBLIC_BASE):].lstrip("/")
    try:
        _client().delete_object(Bucket=_B2_BUCKET, Key=key)
        return True
    except Exception as e:
        print(f"[storage] delete failed for {key}: {e}")
        return False


def extract_key(public_url: str) -> Optional[str]:
    if not _B2_PUBLIC_BASE or not public_url.startswith(_B2_PUBLIC_BASE):
        return None
    return public_url[len(_B2_PUBLIC_BASE):].lstrip("/")
