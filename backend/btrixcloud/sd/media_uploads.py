"""Send a large book or audio file in parts.

Proxies such as Cloudflare limit the size and time of one request. The browser
sends small parts, which go straight into an S3 multipart upload, so nothing is
kept on this server. The last step reads the object back in the background,
then adds it to the library or puts it in place of an older file.
"""

import asyncio
from contextlib import suppress
from datetime import timedelta
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from ..models import Organization, StorageRef
from ..utils import dt_now
from . import storage_io
from .media_storage import MediaStorage, MediaStorageError, is_managed, media_key

logger = structlog.get_logger(__name__)

UPLOADS = "sd_media_uploads"
PART_BYTES = 16 * storage_io.MIB
IDLE = timedelta(hours=24)
HEARTBEAT_SECONDS = 30
STALLED = timedelta(minutes=5)
Doc = dict[str, Any]


class MediaUploads:
    """Reads and writes ``sd_media_uploads``."""

    def __init__(self, mdb: AsyncIOMotorDatabase, store: MediaStorage, clock=dt_now):
        self.coll = mdb[UPLOADS]
        self.store = store
        self.clock = clock
        self.tasks: set[asyncio.Task] = set()

    def _storage(self, storage_id: str):
        storage = self.store.ops.registry.get_s3_storage(storage_id)
        if storage is None:
            raise MediaStorageError("storage_unavailable")
        return storage

    async def create(
        self,
        org: Organization,
        kind: str,
        media_format: str,
        size: int,
        replaces: UUID | None = None,
    ) -> Doc:
        """Open an upload of ``size`` bytes."""
        if replaces:
            old = await self.store.find(org.id, replaces)
            if old["kind"] != kind:
                raise MediaStorageError("media_kind_mismatch")
            if is_managed(old):
                raise MediaStorageError("media_managed")
        ident = uuid4()
        name = media_key(org.id, ident)
        try:
            ref = await self.store.ops.select_storage_ref(org, "upload")
            if ref.custom:
                raise MediaStorageError("storage_unavailable")
            await self.store.check_writable(org.id, ref, size)
            async with storage_io.s3_client(self._storage(ref.name)) as (
                client,
                bucket,
                prefix,
            ):
                opened = await client.create_multipart_upload(
                    Bucket=bucket,
                    Key=prefix + name,
                    ContentType="application/octet-stream",
                )
        except MediaStorageError:
            raise
        except Exception as exc:
            full = "storage_full" in (
                getattr(exc, "code", None),
                getattr(exc, "detail", None),
            )
            code = "storage_full" if full else "storage_unavailable"
            raise MediaStorageError(code) from exc
        now = self.clock()
        part_size = storage_io.part_size_for(size, PART_BYTES)
        doc = {
            "_id": ident,
            "oid": org.id,
            "kind": kind,
            "format": media_format,
            "size": size,
            "partSize": part_size,
            "partCount": -(-size // part_size),
            "parts": {},
            "replaces": replaces,
            "storage": ref.name,
            "filename": name,
            "uploadId": opened["UploadId"],
            "state": "open",
            "created": now,
            "updated": now,
        }
        await self.coll.insert_one(doc)
        return doc

    async def get(self, oid: UUID, upload_id: UUID) -> Doc:
        """One upload of this organization."""
        doc = await self.coll.find_one({"_id": upload_id, "oid": oid})
        if not doc:
            raise MediaStorageError("upload_not_found")
        return doc

    @staticmethod
    def part_length(doc: Doc, number: int) -> int:
        """Exact size of part ``number`` (from 1)."""
        if not 1 <= number <= doc["partCount"]:
            raise MediaStorageError("invalid_media_length")
        return min(doc["partSize"], doc["size"] - (number - 1) * doc["partSize"])

    async def put_part(self, doc: Doc, number: int, body: bytes) -> None:
        """Store one part. Sending the same part again replaces it."""
        if doc["state"] != "open":
            raise MediaStorageError("upload_closed")
        if len(body) != self.part_length(doc, number):
            raise MediaStorageError("invalid_media_length")
        try:
            async with (
                self.store.ops.inflight.writing(doc["storage"]),
                storage_io.s3_client(self._storage(doc["storage"])) as (
                    client,
                    bucket,
                    prefix,
                ),
            ):
                saved = await client.upload_part(
                    Bucket=bucket,
                    Key=prefix + doc["filename"],
                    UploadId=doc["uploadId"],
                    PartNumber=number,
                    Body=BytesIO(body),
                )
        except MediaStorageError:
            raise
        except Exception as exc:
            raise MediaStorageError("storage_unavailable") from exc
        result = await self.coll.update_one(
            {"_id": doc["_id"], "state": "open"},
            {"$set": {f"parts.{number}": saved["ETag"], "updated": self.clock()}},
        )
        if not result.matched_count:
            raise MediaStorageError("upload_closed")

    async def complete(self, doc: Doc) -> Doc:
        """Start the final check. Calling it again changes nothing."""
        if doc["state"] == "open" and len(doc["parts"]) != doc["partCount"]:
            raise MediaStorageError("invalid_media_length")
        claimed = await self.coll.find_one_and_update(
            {"_id": doc["_id"], "state": "open"},
            {"$set": {"state": "finishing", "updated": self.clock()}},
            return_document=ReturnDocument.AFTER,
        )
        if not claimed:
            return await self.get(doc["oid"], doc["_id"])
        task = asyncio.create_task(self._finish(claimed))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return claimed

    async def _beat(self, doc: Doc) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            with suppress(Exception):
                await self.coll.update_one(
                    {"_id": doc["_id"], "state": "finishing"},
                    {"$set": {"updated": self.clock()}},
                )

    async def _end(self, doc: Doc, fields: Doc) -> bool:
        """Leave ``finishing`` once."""
        result = await self.coll.update_one(
            {"_id": doc["_id"], "state": "finishing"},
            {"$set": {**fields, "updated": self.clock()}},
        )
        return bool(result.matched_count)

    async def _finish(self, doc: Doc) -> None:
        beat = asyncio.create_task(self._beat(doc))
        try:
            file_id, existing = await self._add(doc)
            await self._end(
                doc, {"state": "done", "fileId": file_id, "existing": existing}
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            code = getattr(exc, "code", None)
            if not isinstance(exc, MediaStorageError):
                code = "storage_unavailable"
                logger.exception("media_upload_failed", upload_id=str(doc["_id"]))
            if code == "ingest_uncertain":
                await self._end(doc, {"state": "failed", "error": code})
            else:
                await self._fail(doc, str(code))
        finally:
            beat.cancel()

    async def _add(self, doc: Doc) -> tuple[UUID, bool]:
        oid, name, size = doc["oid"], doc["filename"], doc["size"]
        ref = StorageRef(name=doc["storage"])
        if not await self.store.reserve(oid, size):
            raise MediaStorageError("storage_quota_reached")
        await self.coll.update_one({"_id": doc["_id"]}, {"$set": {"charged": True}})
        storage = self._storage(ref.name)
        async with self.store.ops.inflight.writing(ref.name):
            async with storage_io.s3_client(storage) as (client, bucket, prefix):
                await client.complete_multipart_upload(
                    Bucket=bucket,
                    Key=prefix + name,
                    UploadId=doc["uploadId"],
                    MultipartUpload={
                        "Parts": [
                            {"PartNumber": n, "ETag": doc["parts"][str(n)]}
                            for n in range(1, doc["partCount"] + 1)
                        ]
                    },
                )
            digest = await storage_io.hash_object(storage, name)
            if digest.size != size:
                raise MediaStorageError("integrity_error")
            await self.store.check_writable(oid, ref, size)
            new = {
                "format": doc["format"],
                "hash": digest.sha256,
                "filename": name,
                "size": size,
                "storage": ref.model_dump(),
            }
            if doc["replaces"]:
                freed = await self.store.swap(oid, doc["replaces"], new)
                if freed is None:
                    await self._undo(doc)
                    return doc["replaces"], True
                await self.store.release(oid, freed)
                return doc["replaces"], False
            if await self.store.insert(oid, doc["_id"], doc["kind"], new):
                same = await self.store.files.find_one(
                    {"oid": oid, "format": doc["format"], "hash": digest.sha256},
                    {"_id": 1},
                )
                await self._undo(doc)
                return (same or doc)["_id"], True
            return doc["_id"], False

    async def _undo(self, doc: Doc) -> None:
        """Drop the uploaded object and give back the organization's quota."""
        charged = await self.coll.find_one_and_update(
            {"_id": doc["_id"], "charged": True}, {"$set": {"charged": False}}
        )
        if charged:
            await self.store.release(doc["oid"], doc["size"])
        with suppress(Exception):
            async with storage_io.s3_client(self._storage(doc["storage"])) as (
                client,
                bucket,
                prefix,
            ):
                await client.abort_multipart_upload(
                    Bucket=bucket,
                    Key=prefix + doc["filename"],
                    UploadId=doc["uploadId"],
                )
        await self.store.discard(
            StorageRef(name=doc["storage"]), doc["filename"], doc["_id"]
        )

    async def _fail(self, doc: Doc, code: str) -> None:
        if await self._end(doc, {"state": "failed", "error": code}):
            await self._undo(doc)

    async def abort(self, doc: Doc) -> None:
        """Stop an upload that is not being checked yet."""
        gone = await self.coll.find_one_and_delete({"_id": doc["_id"], "state": "open"})
        if gone:
            await self._undo(gone)

    async def settle(self, doc: Doc) -> Doc:
        """Decide the result of a check that a restart cut off."""
        if doc["state"] != "finishing" or doc["updated"] > self.clock() - STALLED:
            return doc
        if await self.store.files.find_one(
            {"oid": doc["oid"], "filename": doc["filename"]}, {"_id": 1}
        ):
            file_id = doc["replaces"] or doc["_id"]
            await self._end(
                doc, {"state": "done", "fileId": file_id, "existing": False}
            )
        else:
            await self._fail(doc, "upload_interrupted")
        return await self.get(doc["oid"], doc["_id"])

    async def cleanup(self) -> None:
        """Remove abandoned uploads and old results."""
        now = self.clock()
        async for doc in self.coll.find(
            {"state": "finishing", "updated": {"$lt": now - STALLED}}
        ):
            await self.settle(doc)
        async for doc in self.coll.find(
            {"state": "open", "updated": {"$lt": now - IDLE}}
        ):
            await self.abort(doc)
        await self.coll.delete_many(
            {"state": {"$in": ["done", "failed"]}, "updated": {"$lt": now - IDLE}}
        )
