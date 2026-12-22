"""Private ebook and audiobook objects in the existing multi-S3 pool.

An importer owns the seekable input. The caller authorizes access to the
associated publication; there is no public-by-default state on a file.
"""

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import UUID, uuid4

import structlog
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError
from starlette.concurrency import run_in_threadpool

from ..models import Organization, StorageRef
from ..utils import dt_now
from . import storage_io
from .file_catalog import MEDIA_FILES, ROOT, FileRef
from .storage_registry import StorageRegistryError
from .storage_select import StorageSelectionError

if TYPE_CHECKING:
    from ..storages import StorageOps

KINDS = ("ebook", "audiobook")
# Leave a reader time to finish before an old file goes
REMOVE_AFTER = timedelta(minutes=10)
logger = structlog.get_logger(__name__)


class MediaStorageError(Exception):
    """Stable error code, with no object paths or provider details."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class MediaIngestCancelled(asyncio.CancelledError):
    """No file registration was attempted; the caller can undo quota charges."""


def media_key(oid: UUID, ident: UUID) -> str:
    """Object name of one upload."""
    return f"{oid}/media/{ident.hex}"


def is_managed(doc: dict[str, Any]) -> bool:
    """Imported from Calibre or Audiobookshelf, which own the file. A change
    made here would conflict with the next import."""
    return (doc.get("sync") or {}).get("status") == "active"


def _same_content(exc: DuplicateKeyError) -> bool:
    details = exc.details or {}
    return details.get("keyPattern") == {
        "oid": 1,
        "format": 1,
        "hash": 1,
    } or "index: sd_media_content dup key" in details.get("errmsg", "")


async def _checked_input(
    stream: BinaryIO, size: int, digest: str
) -> AsyncIterator[bytes]:
    await run_in_threadpool(stream.seek, 0)
    remaining = size
    hasher = hashlib.sha256()
    while remaining:
        chunk = await run_in_threadpool(
            stream.read, min(remaining, storage_io.CHUNK_BYTES)
        )
        if not chunk or len(chunk) > remaining:
            raise MediaStorageError("integrity_error")
        hasher.update(chunk)
        remaining -= len(chunk)
        yield chunk
    if await run_in_threadpool(stream.read, 1) or hasher.hexdigest() != digest:
        raise MediaStorageError("integrity_error")


async def _checked_output(
    body, length: int, digest: str | None
) -> AsyncIterator[bytes]:
    hasher = hashlib.sha256() if digest else None
    try:
        async for chunk in body.iter_chunks(storage_io.CHUNK_BYTES):
            length -= len(chunk)
            if length < 0:
                raise MediaStorageError("integrity_error")
            if hasher:
                hasher.update(chunk)
                # Stop before delivering the final bytes of a corrupt object.
                if not length and hasher.hexdigest() != digest:
                    raise MediaStorageError("integrity_error")
            yield chunk
    except MediaStorageError:
        raise
    except Exception as exc:
        raise MediaStorageError("storage_unavailable") from exc
    if length:
        raise MediaStorageError("integrity_error")


class MediaStorage:
    def __init__(self, mdb: AsyncIOMotorDatabase, storage_ops: "StorageOps"):
        self.files = mdb[MEDIA_FILES]
        self.orgs = mdb["organizations"]
        self.ops = storage_ops

    async def discard(self, ref: StorageRef, name: str, ident: UUID) -> None:
        # A delayed S3 completion may outlive a cancelled request. The worker
        # rechecks the file reference before deleting this attempt's unique key.
        try:
            await self.ops.pending_deletes.schedule(
                ref.name,
                name,
                ref=FileRef(MEDIA_FILES, ident, ROOT),
                not_before=dt_now() + timedelta(hours=1),
                reason="media_ingest_failed",
            )
        except Exception:
            logger.warning(
                "media_cleanup_pending", file_id=str(ident), storage_id=ref.name
            )

    async def check_writable(self, oid: UUID, ref: StorageRef, size: int) -> None:
        if not await self.orgs.find_one(
            {"_id": oid, "readOnly": {"$ne": True}}, {"_id": 1}
        ):
            raise MediaStorageError("storage_unavailable")
        await self.ops.registry.require_writable(ref.name)
        backend = await self.ops.registry.get(ref.name)
        # Like ordinary uploads this is an admission check, not a distributed
        # reservation. Concurrent writes can still cross the quota.
        if backend.quotaBytes and size + backend.usedBytes > backend.quotaBytes:
            raise MediaStorageError("storage_full")

    async def reserve(self, oid: UUID, size: int) -> bool:
        """Charge the organization, unless that would exceed its quota."""
        used = {"$ifNull": ["$bytesStored", 0]}
        quota = {"$ifNull": ["$quotas.storageQuota", 0]}
        result = await self.orgs.update_one(
            {
                "_id": oid,
                "readOnly": {"$ne": True},
                "$expr": {
                    "$or": [
                        {"$eq": [quota, 0]},
                        {"$lt": [{"$add": [used, size]}, quota]},
                    ]
                },
            },
            {"$inc": {"bytesStored": size, "bytesStoredUploads": size}},
        )
        return bool(result.matched_count)

    async def release(self, oid: UUID, size: int) -> None:
        """Give back what ``reserve`` charged."""
        await self.orgs.update_one(
            {"_id": oid},
            {"$inc": {"bytesStored": -size, "bytesStoredUploads": -size}},
        )

    async def find(self, oid: UUID, file_id: UUID) -> dict[str, Any]:
        """The current record of a file."""
        doc = await self.files.find_one(
            {"_id": file_id, "oid": oid, "retiring": {"$ne": True}}
        )
        if not doc:
            raise MediaStorageError("media_not_found")
        return doc

    async def insert(
        self, oid: UUID, ident: UUID, kind: str, new: dict[str, Any]
    ) -> bool:
        """Add a stored file. True if the library already has this content."""
        try:
            await self.files.insert_one(
                {"_id": ident, "oid": oid, "kind": kind, "created": dt_now(), **new}
            )
        except DuplicateKeyError as exc:
            if not _same_content(exc):
                raise MediaStorageError("ingest_uncertain") from exc
            return True
        except Exception as exc:
            # A timeout is not evidence of a failed insert
            raise MediaStorageError("ingest_uncertain") from exc
        await self.ops.inc_storage_usage(
            StorageRef.model_validate(new["storage"]), new["size"], 1
        )
        return False

    async def _retire(self, doc: dict[str, Any], reason: str) -> None:
        # Scheduled before the record changes: if that change never happens,
        # the worker finds the file still in use and keeps it. Replicas follow
        # once no record names them.
        await self.ops.pending_deletes.schedule(
            doc["storage"]["name"],
            doc["filename"],
            ref=FileRef(MEDIA_FILES, doc["_id"], ROOT),
            not_before=dt_now() + REMOVE_AFTER,
            reason=reason,
            size=doc["size"],
        )

    @staticmethod
    def _unchanged(doc: dict[str, Any]) -> dict[str, Any]:
        # A migration can move the file to another bucket in the meantime
        return {
            "_id": doc["_id"],
            "oid": doc["oid"],
            "filename": doc["filename"],
            "storage.name": doc["storage"]["name"],
            "retiring": {"$ne": True},
            "sync.status": {"$ne": "active"},
        }

    async def swap(self, oid: UUID, file_id: UUID, new: dict[str, Any]) -> int | None:
        """Point a record at a new object. Its id, title and visibility stay.
        Returns the size of the old file, or None if the content is the same."""
        for _ in range(3):
            old = await self.find(oid, file_id)
            if is_managed(old):
                raise MediaStorageError("media_managed")
            if (old["format"], old["hash"]) == (new["format"], new["hash"]):
                return None
            await self._retire(old, "media_replaced")
            try:
                result = await self.files.update_one(
                    self._unchanged(old),
                    # No longer the file that an earlier import knew
                    {"$set": {**new, "modified": dt_now()}, "$unset": {"sync": ""}},
                )
            except DuplicateKeyError as exc:
                raise MediaStorageError("duplicate_media") from exc
            except Exception as exc:
                raise MediaStorageError("ingest_uncertain") from exc
            if result.matched_count:
                for doc, sign in ((new, 1), (old, -1)):
                    await self.ops.inc_storage_usage(
                        StorageRef.model_validate(doc["storage"]),
                        sign * doc["size"],
                        sign,
                    )
                return old["size"]
        raise MediaStorageError("storage_unavailable")

    async def remove(self, oid: UUID, file_id: UUID) -> dict[str, Any]:
        """Delete a file for good. Returns its last record."""
        for _ in range(3):
            old = await self.find(oid, file_id)
            if is_managed(old):
                raise MediaStorageError("media_managed")
            await self._retire(old, "media_deleted")
            if (await self.files.delete_one(self._unchanged(old))).deleted_count:
                await self.ops.inc_storage_usage(
                    StorageRef.model_validate(old["storage"]), -old["size"], -1
                )
                await self.release(oid, old["size"])
                return old
        raise MediaStorageError("storage_unavailable")

    async def ingest(
        self,
        org: Organization,
        kind: str,
        stream: BinaryIO,
        *,
        size: int,
        sha256: str,
        media_format: str | None = None,
    ) -> UUID:
        """Verify against the import manifest and read back before registration."""
        digest = (
            storage_io.normalize_sha256(sha256) if isinstance(sha256, str) else None
        )
        if (
            kind not in KINDS
            or (
                media_format is not None
                and media_format
                not in (("pdf", "epub") if kind == "ebook" else ("mp3", "m4b"))
            )
            or type(size) is not int
            or not 0 < size <= 5 * 1024**4
            or not digest
            or not isinstance(org.id, UUID)
        ):
            raise MediaStorageError("invalid_media")
        if not self.ops.registry.is_loaded():
            raise MediaStorageError("storage_unavailable")
        ident = uuid4()
        name = media_key(org.id, ident)
        registering = False
        duplicate = False
        try:
            ref = await self.ops.select_storage_ref(org, "upload")
            storage = self.ops.registry.get_s3_storage(ref.name)
            if ref.custom or storage is None:
                raise MediaStorageError("storage_unavailable")
            async with self.ops.inflight.writing(ref.name):
                await self.check_writable(org.id, ref, size)
                try:
                    async with storage_io.s3_client(storage) as (
                        client,
                        bucket,
                        prefix,
                    ):
                        await storage_io._multipart(
                            client,
                            bucket,
                            prefix + name,
                            _checked_input(stream, size, digest),
                            storage_io.part_size_for(size),
                            "application/octet-stream",
                        )
                    actual = await storage_io.hash_object(storage, name)
                    if actual != storage_io.ObjectDigest(size, digest):
                        raise MediaStorageError("integrity_error")
                    await self.check_writable(org.id, ref, size)
                except BaseException:
                    await self.discard(ref, name, ident)
                    raise
                # A timeout is not evidence of a failed insert. Only the known
                # content index conflict with a different key is safe to discard.
                registering = True
                content = {"oid": org.id, "format": media_format, "hash": digest}
                try:
                    await self.files.insert_one(
                        {
                            **content,
                            "_id": ident,
                            "kind": kind,
                            "filename": name,
                            "size": size,
                            "storage": ref.model_dump(),
                            "created": dt_now(),
                        }
                    )
                except DuplicateKeyError as exc:
                    if not media_format or not _same_content(exc):
                        raise
                    existing = await self.files.find_one(content, {"filename": 1})
                    if (
                        not existing
                        or existing["_id"] == ident
                        or not existing.get("filename")
                        or existing["filename"] == name
                    ):
                        raise
                    await self.discard(ref, name, ident)
                    duplicate = True
                else:
                    await self.ops.inc_storage_usage(ref, size, 1)
        except (Exception, asyncio.CancelledError) as exc:
            if registering:
                logger.warning(
                    "media_ingest_uncertain", file_id=str(ident), storage_id=ref.name
                )
            if isinstance(exc, asyncio.CancelledError):
                if not registering:
                    raise MediaIngestCancelled() from exc
                raise
            if registering:
                raise MediaStorageError("ingest_uncertain") from exc
            if isinstance(exc, MediaStorageError):
                raise
            if isinstance(
                exc, (StorageSelectionError, StorageRegistryError, HTTPException)
            ):
                code = getattr(exc, "code", getattr(exc, "detail", None))
                if code == "storage_full":
                    raise MediaStorageError("storage_full") from exc
            raise MediaStorageError("storage_unavailable") from exc
        if duplicate:
            raise MediaStorageError("duplicate_media")
        return ident

    @asynccontextmanager
    async def open_range(
        self, oid: UUID, file_id: UUID, start: int, end: int
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        """Open one inclusive byte range. Close the S3 stream even on disconnect."""
        if not isinstance(oid, UUID) or not isinstance(file_id, UUID):
            raise MediaStorageError("media_not_found")
        doc = await self.files.find_one(
            {
                "_id": file_id,
                "oid": oid,
                "kind": {"$in": list(KINDS)},
                "storage.custom": False,
                "retiring": {"$ne": True},
            }
        )
        if not doc or not await self.orgs.find_one({"_id": oid}, {"_id": 1}):
            raise MediaStorageError("media_not_found")
        name = str(doc.get("filename"))
        # A replaced file keeps its id, so the object name can differ from it
        if not re.fullmatch(f"{oid}/media/[0-9a-f]{{32}}", name):
            raise MediaStorageError("media_not_found")
        size = doc.get("size")
        raw_digest = doc.get("hash")
        digest = (
            storage_io.normalize_sha256(raw_digest)
            if isinstance(raw_digest, str)
            else None
        )
        if type(size) is not int or size <= 0 or not digest:
            raise MediaStorageError("integrity_error")
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start <= end < size
        ):
            raise MediaStorageError("invalid_range")
        length = end - start + 1
        async with AsyncExitStack() as stack:
            try:
                primary = StorageRef.model_validate(doc["storage"])
                refs = await self.ops.sign_storage_refs(primary, [name])
                ref = refs[name]
                storage = self.ops.registry.get_s3_storage(ref.name)
                if not storage or not self.ops._sd_readable(ref.name):
                    raise MediaStorageError("storage_unavailable")
                client, bucket, prefix = await stack.enter_async_context(
                    storage_io.s3_client(storage)
                )
                response = await client.get_object(
                    Bucket=bucket, Key=prefix + name, Range=f"bytes={start}-{end}"
                )
                body = response["Body"]
                await stack.enter_async_context(body)
                if (
                    response.get("ContentLength") != length
                    or response.get("ContentRange") != f"bytes {start}-{end}/{size}"
                ):
                    raise MediaStorageError("integrity_error")
            except MediaStorageError:
                raise
            except Exception as exc:
                raise MediaStorageError("storage_unavailable") from exc
            yield _checked_output(body, length, digest if size == length else None)
