"""Integrity checks of stored files (design 2.10): ``sd_file_checks``.

quick: HEAD the object and compare its size with the file record.
deep: read the whole object and compare its SHA-256 with the record; WACZ
files must also be zips with ``datapackage.json`` and ``pages/``.

The latest result per (kind, bucket, file) is kept; ``_id`` is
``<kind>:<storageId>/<filename>``.
"""

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import UUID

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel

from ..utils import dt_now
from .file_catalog import FileRef, ref_points_to
from .storage_io import (
    ObjectDigest,
    RateLimiter,
    describe_error,
    hash_object,
    head_size,
    normalize_sha256,
    wacz_problem,
)
from .storage_replicas import REPLICAS_COLLECTION, replica_id
from .worker_jobs import check_leadership

if TYPE_CHECKING:
    from ..models import S3Storage

CHECKS_COLLECTION = "sd_file_checks"


class FileCheckKind(StrEnum):
    """quick: size only. deep: SHA-256 and WACZ structure."""

    QUICK = "quick"
    DEEP = "deep"


class FileCheckOut(BaseModel):
    """One check result, as the failed-checks API returns it."""

    filename: str
    storageId: str
    kind: FileCheckKind
    ok: bool
    error: str | None = None
    checkedAt: datetime
    size: int | None = None
    oid: UUID | None = None


def check_id(kind: FileCheckKind, storage_id: str, filename: str) -> str:
    """Document id of the latest ``kind`` check of a file in a bucket."""
    return f"{kind.value}:{storage_id}/{filename}"


async def quick_check(storage: "S3Storage", filename: str, size: int) -> str | None:
    """None if the object exists with ``size`` bytes, else an error code."""
    try:
        found = await head_size(storage, filename)
    # pylint: disable=broad-exception-caught
    except Exception as exc:
        return describe_error(exc)
    if found is None:
        return "object_missing"
    if found != size:
        return "size_mismatch"
    return None


# pylint: disable=too-many-arguments
async def deep_check(
    storage: "S3Storage",
    filename: str,
    size: int,
    expected_hash: str | None,
    *,
    limiter: RateLimiter | None = None,
    check_wacz: bool = True,
) -> tuple[str | None, ObjectDigest | None]:
    """(error code or None, digest of what was read or None). With
    ``check_wacz`` False only size and SHA-256 are compared (replicas: the
    zip structure is a property of the source file)."""
    try:
        digest = await hash_object(storage, filename, limiter=limiter)
    # pylint: disable=broad-exception-caught
    except Exception as exc:
        return describe_error(exc), None
    if digest.size != size:
        return "size_mismatch", digest
    expected = normalize_sha256(expected_hash)
    if expected is None:
        return "hash_unknown", digest
    if digest.sha256 != expected:
        return "sha256_mismatch", digest
    problem = None
    if check_wacz and filename.endswith(".wacz"):
        try:
            problem = await wacz_problem(storage, filename)
        # pylint: disable=broad-exception-caught
        except Exception as exc:
            problem = describe_error(exc)
    return problem, digest


class FileChecks:
    """Reads and writes ``sd_file_checks``."""

    def __init__(self, mdb: AsyncIOMotorDatabase, clock=dt_now):
        self.mdb = mdb
        self.coll = mdb[CHECKS_COLLECTION]
        self.clock = clock

    # pylint: disable=too-many-arguments
    async def record(
        self,
        storage_id: str,
        filename: str,
        kind: FileCheckKind,
        *,
        ok: bool,
        error: str | None = None,
        size: int | None = None,
        oid: UUID | None = None,
        ref: FileRef | None = None,
        replica: bool = False,
    ) -> None:
        """Store the latest result of one check."""
        check_leadership()
        await self.coll.update_one(
            {"_id": check_id(kind, storage_id, filename)},
            {
                "$set": {
                    "storageId": storage_id,
                    "filename": filename,
                    "kind": kind.value,
                    "ok": ok,
                    "error": None if ok else error,
                    "checkedAt": self.clock(),
                    "checkVersion": ObjectId(),
                    "size": size,
                    "oid": oid,
                    "ref": ref.to_doc() if ref else None,
                    "target": "replica" if replica else "file",
                }
            },
            upsert=True,
        )

    async def forget(self, storage_id: str, filename: str) -> int:
        """Drop all results of a file in a bucket (it moved away)."""
        check_leadership()
        res = await self.coll.delete_many(
            {"storageId": storage_id, "filename": filename}
        )
        return res.deleted_count

    async def failed(
        self, storage_id: str, *, page: int = 1, page_size: int = 100
    ) -> tuple[list[FileCheckOut], int]:
        """Failed results in a bucket, newest first."""
        query = {"storageId": storage_id, "ok": False}
        total = await self.coll.count_documents(query)
        cursor = (
            self.coll.find(query)
            .sort([("checkedAt", -1), ("_id", 1)])
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        items = [FileCheckOut.model_validate(doc) async for doc in cursor]
        return items, total

    async def _still_there(self, doc: dict[str, Any]) -> bool:
        if doc.get("target") == "replica":
            replica = await self.mdb[REPLICAS_COLLECTION].find_one(
                {"_id": replica_id(doc["storageId"], doc["filename"])},
                {"deleteAfter": 1},
            )
            return replica is not None and replica.get("deleteAfter") is None
        if not doc.get("ref"):
            return True
        return await ref_points_to(
            self.mdb, FileRef.from_doc(doc["ref"]), doc["filename"], doc["storageId"]
        )

    async def prune_stale(self) -> int:
        """Remove failed results of files deleted or moved since."""
        removed = 0
        async for doc in self.coll.find({"ok": False}):
            if not await self._still_there(doc):
                # A recheck may have replaced this failure while we looked up
                # its file. Timestamps alone cannot distinguish same-second runs.
                check_leadership()
                result = await self.coll.delete_one(
                    {
                        "_id": doc["_id"],
                        "ok": False,
                        "checkVersion": doc.get("checkVersion"),
                    }
                )
                removed += result.deleted_count
        return removed
