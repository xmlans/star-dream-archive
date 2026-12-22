"""S3 object operations of the worker (design 2.8-2.10).

Everything works on upstream ``S3Storage`` values from the registry cache.
The object key of a file is the storage's key prefix plus the file record's
``filename``, the same rule as ``StorageOps.get_s3_client``. Copies stream
through the worker part by part and hash the bytes on the way, so memory
stays bounded by one part whatever the file size.
"""

import asyncio
import base64
import hashlib
import io
import math
import re
import time
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiobotocore.session
from aiobotocore.config import AioConfig
from botocore.exceptions import ClientError, IncompleteReadError
from remotezip import RemoteZip

from .storage_probe import classify_error
from .worker_jobs import check_leadership

if TYPE_CHECKING:
    from ..models import S3Storage

MIB = 1024 * 1024
USER_AGENT = "Star Dream AI support@xmyun.org"
CHUNK_BYTES = MIB
PART_BYTES = 8 * MIB
MAX_PARTS = 9000
CONNECT_TIMEOUT_SECONDS = 10
READ_TIMEOUT_SECONDS = 60
PRESIGN_SECONDS = 3600
SHA256_RE = re.compile(r"^(?:sha256:)?([0-9a-fA-F]{64})$")
MISSING_OBJECT_CODES = ("NoSuchKey", "404", "NotFound")


class StorageIOError(Exception):
    """An object operation failed; ``code`` is a short error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ObjectDigest:
    """Bytes read and their SHA-256 (hex)."""

    size: int
    sha256: str


def normalize_sha256(value: str | None) -> str | None:
    """Lowercase hex SHA-256 from a file record's ``hash`` (bare hex, or with
    a ``sha256:`` prefix); None if it is not a SHA-256."""
    if not value:
        return None
    match = SHA256_RE.match(value.strip())
    return match.group(1).lower() if match else None


class RateLimiter:  # pylint: disable=too-few-public-methods
    """Keeps the average rate since creation at most ``bytes_per_second``
    (0 or less: no limit)."""

    def __init__(
        self,
        bytes_per_second: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        self.rate = bytes_per_second
        self.clock = clock
        self.sleep = sleep
        self.start = clock()
        self.total = 0

    async def consume(self, size: int) -> None:
        """Account for ``size`` bytes; sleeps while ahead of the rate."""
        if self.rate <= 0:
            return
        self.total += size
        ahead = self.total / self.rate - (self.clock() - self.start)
        if ahead > 0:
            await self.sleep(ahead)


def split_storage(storage: "S3Storage") -> tuple[str, str, str]:
    """(endpoint without path, bucket, key prefix), as StorageOps does."""
    url = storage.endpoint_url
    if not url.endswith("/"):
        url += "/"
    parts = urlsplit(url)
    bucket, _, prefix = parts.path[1:].partition("/")
    return f"{parts.scheme}://{parts.netloc}", bucket, prefix


def part_size_for(total: int, part_size: int = PART_BYTES) -> int:
    """Part size keeping an upload of ``total`` bytes under MAX_PARTS parts
    (rounded up to whole MiB)."""
    needed = math.ceil(total / MAX_PARTS)
    return max(part_size, math.ceil(needed / MIB) * MIB)


@asynccontextmanager
async def s3_client(storage: "S3Storage") -> AsyncIterator[tuple[Any, str, str]]:
    """(client, bucket, key prefix). Same addressing as upstream's client."""
    endpoint, bucket, prefix = split_storage(storage)
    config = AioConfig(
        user_agent=USER_AGENT,
        # Presigned uploads must tolerate the gateway's Content-Type header.
        # The SDK may otherwise default to legacy S3 signing in us-east-1.
        signature_version="s3v4",
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        read_timeout=READ_TIMEOUT_SECONDS,
        retries={"max_attempts": 3, "mode": "standard"},
        request_checksum_calculation="WHEN_REQUIRED",
        response_checksum_validation="WHEN_REQUIRED",
    )
    session = aiobotocore.session.get_session()
    async with session.create_client(
        "s3",
        region_name=storage.region or "us-east-1",
        endpoint_url=endpoint,
        aws_access_key_id=storage.access_key,
        aws_secret_access_key=storage.secret_key,
        config=config,
    ) as client:
        yield client, bucket, prefix


def _error_code(exc: BaseException) -> tuple[str, int | None]:
    if not isinstance(exc, ClientError):
        return "", None
    code = str(exc.response.get("Error", {}).get("Code", ""))
    return code, exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")


def _missing_object(exc: BaseException) -> bool:
    code, status = _error_code(exc)
    if code == "NoSuchBucket":
        return False
    return code in MISSING_OBJECT_CODES or status == 404


def describe_error(exc: BaseException) -> str:
    """Short error code for an object operation."""
    if isinstance(exc, StorageIOError):
        return exc.code
    if _missing_object(exc):
        return "object_missing"
    return classify_error(exc)


async def head_size(storage: "S3Storage", filename: str) -> int | None:
    """Object size, or None if the object does not exist."""
    async with s3_client(storage) as (client, bucket, prefix):
        try:
            head = await client.head_object(Bucket=bucket, Key=prefix + filename)
        except ClientError as exc:
            if _missing_object(exc):
                return None
            raise
    return int(head["ContentLength"])


async def _get(client: Any, bucket: str, key: str) -> dict[str, Any]:
    try:
        return await client.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if _missing_object(exc):
            raise StorageIOError("object_missing") from exc
        raise


@asynccontextmanager
async def _source(storage: "S3Storage", filename: str) -> AsyncIterator[dict[str, Any]]:
    async with s3_client(storage) as (client, bucket, prefix):
        response = await _get(client, bucket, prefix + filename)
        async with response["Body"]:
            yield response


async def _chunks(
    response: dict[str, Any], hasher: Any, limiter: RateLimiter | None
) -> AsyncIterator[bytes]:
    # StreamingBody.__aenter__ returns the raw response. Keep the wrapper
    # for iteration so aiobotocore validates the declared content length.
    remaining = int(response["ContentLength"])
    body = response["Body"]
    try:
        async for chunk in body.iter_chunks(CHUNK_BYTES):
            remaining -= len(chunk)
            if remaining < 0:
                raise StorageIOError("source_size_changed")
            hasher.update(chunk)
            if limiter:
                await limiter.consume(len(chunk))
            yield chunk
    except IncompleteReadError as exc:
        raise StorageIOError("source_size_changed") from exc
    if remaining:
        raise StorageIOError("source_size_changed")


async def hash_object(
    storage: "S3Storage", filename: str, *, limiter: RateLimiter | None = None
) -> ObjectDigest:
    """Read the whole object and hash it."""
    hasher = hashlib.sha256()
    async with _source(storage, filename) as resp:
        async for _ in _chunks(resp, hasher, limiter):
            pass
    return ObjectDigest(int(resp["ContentLength"]), hasher.hexdigest())


# pylint: disable=too-many-arguments
async def _multipart(
    client: Any,
    bucket: str,
    key: str,
    chunks: AsyncIterator[bytes],
    part_size: int,
    content_type: str,
) -> None:
    check_leadership()
    upload = await client.create_multipart_upload(
        Bucket=bucket, Key=key, ContentType=content_type
    )
    upload_params = {"Bucket": bucket, "Key": key, "UploadId": upload["UploadId"]}
    parts: list[dict[str, Any]] = []
    buf = io.BytesIO()

    async def flush() -> None:
        nonlocal buf
        buf.seek(0)
        number = len(parts) + 1
        check_leadership()
        resp = await client.upload_part(
            **upload_params,
            PartNumber=number,
            Body=buf,
        )
        parts.append({"PartNumber": number, "ETag": resp["ETag"]})
        buf = io.BytesIO()

    try:
        async for chunk in chunks:
            buf.write(chunk)
            if buf.tell() >= part_size:
                await flush()
        # The stream has validated the size before we publish anything.
        if buf.tell() or not parts:
            await flush()
        check_leadership()
        await client.complete_multipart_upload(
            **upload_params, MultipartUpload={"Parts": parts}
        )
    except BaseException:
        # Best-effort cleanup, even on lease loss. Only abort this upload ID.
        with suppress(Exception):
            await client.abort_multipart_upload(**upload_params)
        raise


async def copy_object(
    source: "S3Storage",
    target: "S3Storage",
    filename: str,
    *,
    limiter: RateLimiter | None = None,
    part_size: int = PART_BYTES,
) -> ObjectDigest:
    """Stream ``filename`` from ``source`` to ``target``; returns size and
    SHA-256 of the bytes that were written."""
    hasher = hashlib.sha256()
    async with _source(source, filename) as resp:
        total = int(resp["ContentLength"])
        content_type = resp.get("ContentType") or "application/octet-stream"
        async with s3_client(target) as (dst, bucket, prefix):
            chunks = _chunks(resp, hasher, limiter)
            if total < part_size:
                data = io.BytesIO()
                async for chunk in chunks:
                    data.write(chunk)
                data.seek(0)
                check_leadership()
                await dst.put_object(
                    Bucket=bucket,
                    Key=prefix + filename,
                    Body=data,
                    ContentType=content_type,
                )
            else:
                await _multipart(
                    dst,
                    bucket,
                    prefix + filename,
                    chunks,
                    part_size_for(total, part_size),
                    content_type,
                )
    return ObjectDigest(total, hasher.hexdigest())


async def delete_object(storage: "S3Storage", filename: str) -> None:
    """Delete one object (no error if it does not exist)."""
    async with s3_client(storage) as (client, bucket, prefix):
        check_leadership()
        await client.delete_object(Bucket=bucket, Key=prefix + filename)


def _delete_checksum(params: dict[str, Any], **_kwargs: Any) -> None:
    # Older MinIO requires the Content-MD5 of the serialized DeleteObjects XML
    # even when the client sends a newer checksum as well.
    digest = hashlib.md5(params["body"], usedforsecurity=False).digest()
    params["headers"]["Content-MD5"] = base64.b64encode(digest).decode("ascii")


async def delete_prefix(
    storage: "S3Storage", sub_prefix: str, *, batch: int = 1000
) -> int:
    """Delete every object under the storage prefix + ``sub_prefix``;
    returns how many were deleted."""
    if not sub_prefix.endswith("/"):
        raise ValueError("sub_prefix must end with '/'")
    deleted = 0
    async with s3_client(storage) as (client, bucket, prefix):
        client.meta.events.register("before-call.s3.DeleteObjects", _delete_checksum)
        while True:
            page = await client.list_objects_v2(
                Bucket=bucket, Prefix=prefix + sub_prefix, MaxKeys=batch
            )
            keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if not keys:
                return deleted
            check_leadership()
            resp = await client.delete_objects(
                Bucket=bucket, Delete={"Objects": keys, "Quiet": True}
            )
            if resp.get("Errors"):
                raise StorageIOError(f"delete_failed:{len(resp['Errors'])}")
            deleted += len(keys)


async def presign_get(
    storage: "S3Storage", filename: str, expires: int = PRESIGN_SECONDS
) -> str:
    """Signed GET URL on the internal endpoint (for the worker only)."""
    async with s3_client(storage) as (client, bucket, prefix):
        return await client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket, "Key": prefix + filename},
            ExpiresIn=expires,
        )


def _zip_problem(url: str) -> str | None:
    try:
        with RemoteZip(
            url,
            timeout=READ_TIMEOUT_SECONDS,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=False,
        ) as archive:
            names = archive.namelist()
    except zipfile.BadZipFile:
        return "wacz_invalid:not_zip"
    if "datapackage.json" not in names:
        return "wacz_invalid:no_datapackage"
    if not any(name.startswith("pages/") for name in names):
        return "wacz_invalid:no_pages"
    return None


async def wacz_problem(storage: "S3Storage", filename: str) -> str | None:
    """None if the object is a zip with ``datapackage.json`` and ``pages/``,
    else a ``wacz_invalid:*`` code. Reads only the zip directory."""
    url = await presign_get(storage, filename)
    return await asyncio.to_thread(_zip_problem, url)
