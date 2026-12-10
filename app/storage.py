"""All S3 code is in this one file. It uses aioboto3, so nothing blocks the event loop.

On AWS the app uses its IAM role (leave AWS_ACCESS_KEY_ID empty). For MinIO or LocalStack set S3_ENDPOINT_URL.
"""
import logging

import aioboto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import get_settings

log = logging.getLogger("app.storage")
_session = aioboto3.Session()

ALLOWED_TYPES = {"image/jpeg": "jpg", "image/png": "png", "application/pdf": "pdf"}


def _client():
    s = get_settings()
    return _session.client(
        "s3",
        region_name=s.s3_region,
        endpoint_url=s.s3_endpoint_url,
        aws_access_key_id=s.aws_access_key_id,
        aws_secret_access_key=s.aws_secret_access_key,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def sniff(first_bytes: bytes) -> tuple[str, str] | None:
    """The real file type, read from the first bytes of the file. The file name is never trusted."""
    if first_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if first_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if first_bytes.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    return None


async def presign_upload(key: str, content_type: str) -> dict:
    """Pre-signed POST (not PUT), because a signed POST policy lets S3 enforce the size limit and the type."""
    s = get_settings()
    async with _client() as c:
        return await c.generate_presigned_post(
            s.s3_bucket, key,
            Fields={"Content-Type": content_type},
            Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, s.receipt_max_bytes]],
            ExpiresIn=s.receipt_upload_seconds,
        )


async def presign_download(key: str) -> str:
    s = get_settings()
    async with _client() as c:
        return await c.generate_presigned_url(
            "get_object", Params={"Bucket": s.s3_bucket, "Key": key}, ExpiresIn=s.receipt_download_seconds)


async def object_size(key: str) -> int | None:
    """Size in bytes, or None when the file does not exist."""
    async with _client() as c:
        try:
            head = await c.head_object(Bucket=get_settings().s3_bucket, Key=key)
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return int(head["ContentLength"])


async def read_first_bytes(key: str, count: int = 16) -> bytes:
    async with _client() as c:
        response = await c.get_object(Bucket=get_settings().s3_bucket, Key=key, Range=f"bytes=0-{count - 1}")
        return await response["Body"].read()


async def delete_object(key: str) -> bool:
    """Returns False when S3 fails, so the caller keeps the key in the cleanup table and the worker retries later."""
    try:
        async with _client() as c:
            await c.delete_object(Bucket=get_settings().s3_bucket, Key=key)
        return True
    except Exception:  # noqa: BLE001 - whatever the reason, "try again later" is the right answer
        log.exception("could not delete %s from S3", key)
        return False
