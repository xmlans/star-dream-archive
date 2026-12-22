"""Replica records ``sd_file_replicas`` (design 2.8).

One document per (replica bucket, file); ``_id`` is ``<storageId>/<filename>``.
``ref`` points at the file record, so the worker can tell whether the file
still exists. Replicas of files that are gone get ``deleteAfter`` and are
removed from the bucket after that time.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from motor.motor_asyncio import AsyncIOMotorCollection, AsyncIOMotorDatabase
from pydantic import BaseModel

from ..utils import dt_now
from .file_catalog import FileEntry
from .worker_jobs import check_leadership

REPLICAS_COLLECTION = "sd_file_replicas"


class ReplicaState(StrEnum):
    """pending: copy started. copied: present, size checked. verified: SHA-256
    matches the file record. failed: copy or check failed (see ``error``)."""

    PENDING = "pending"
    COPIED = "copied"
    VERIFIED = "verified"
    FAILED = "failed"


class FileReplica(BaseModel):
    """One copy of a file in a replica bucket."""

    id: str
    storageId: str
    sourceStorageId: str
    filename: str
    size: int = 0
    sha256: str | None = None
    state: ReplicaState
    oid: UUID | None = None
    ref: dict[str, Any] | None = None
    copiedAt: datetime | None = None
    verifiedAt: datetime | None = None
    error: str | None = None
    deleteAfter: datetime | None = None

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> "FileReplica":
        """From a MongoDB document."""
        return cls(id=doc["_id"], **{k: v for k, v in doc.items() if k != "_id"})


def replica_id(storage_id: str, filename: str) -> str:
    """Document id of the replica of ``filename`` in ``storage_id``."""
    return f"{storage_id}/{filename}"


class ReplicaStore:
    """Reads and writes ``sd_file_replicas``."""

    def __init__(self, mdb: AsyncIOMotorDatabase, clock=dt_now):
        self.coll = mdb[REPLICAS_COLLECTION]
        self.clock = clock

    async def _find(self, query: dict[str, Any], limit: int = 0) -> list[FileReplica]:
        cursor = self.coll.find(query).sort("_id", 1)
        if limit:
            cursor = cursor.limit(limit)
        return [FileReplica.from_doc(doc) async for doc in cursor]

    async def for_filename(self, filename: str) -> list[FileReplica]:
        """All replicas of one file."""
        return await self._find({"filename": filename})

    async def verified_for(
        self, filenames: list[str], exclude: str | None = None
    ) -> dict[str, list[str]]:
        """filename -> replica buckets holding a verified, live copy."""
        query: dict[str, Any] = {
            "filename": {"$in": filenames},
            "state": ReplicaState.VERIFIED.value,
            "deleteAfter": None,
        }
        if exclude:
            query["storageId"] = {"$ne": exclude}
        out: dict[str, list[str]] = {}
        cursor = self.coll.find(query, {"filename": 1, "storageId": 1})
        async for doc in cursor.sort("storageId", 1):
            out.setdefault(doc["filename"], []).append(doc["storageId"])
        return out

    async def record(
        self,
        entry: FileEntry,
        storage_id: str,
        *,
        state: ReplicaState,
        sha256: str | None = None,
        error: str | None = None,
    ) -> None:
        """Create or overwrite the replica of ``entry`` in ``storage_id``."""
        now = self.clock()
        values: dict[str, Any] = {
            "storageId": storage_id,
            "sourceStorageId": entry.storage_name,
            "filename": entry.filename,
            "size": entry.size,
            "oid": entry.oid,
            "ref": entry.ref.to_doc(),
            "state": state.value,
            "sha256": sha256,
            "error": error,
            "deleteAfter": None,
        }
        if state in (ReplicaState.COPIED, ReplicaState.VERIFIED):
            values["copiedAt"] = now
        if state == ReplicaState.VERIFIED:
            values["verifiedAt"] = now
        check_leadership()
        await self.coll.update_one(
            {"_id": replica_id(storage_id, entry.filename)},
            {"$set": values},
            upsert=True,
        )

    async def mark(
        self,
        rid: str,
        *,
        state: ReplicaState,
        sha256: str | None = None,
        error: str | None = None,
    ) -> None:
        """Change the state of an existing replica (after a check)."""
        values: dict[str, Any] = {"state": state.value, "error": error}
        if sha256:
            values["sha256"] = sha256
        if state == ReplicaState.VERIFIED:
            values["verifiedAt"] = self.clock()
        check_leadership()
        await self.coll.update_one({"_id": rid, "deleteAfter": None}, {"$set": values})

    async def move_source(self, filename: str, old: str, new: str) -> int:
        """The primary copy moved from bucket ``old`` to ``new`` (migration)."""
        res = await self.coll.update_many(
            {"filename": filename, "sourceStorageId": old},
            {"$set": {"sourceStorageId": new}},
        )
        return res.modified_count

    async def live_batch(self, after: str | None, limit: int) -> list[FileReplica]:
        """Replicas not marked for deletion, in ``_id`` order after ``after``."""
        query: dict[str, Any] = {"deleteAfter": None}
        if after is not None:
            query["_id"] = {"$gt": after}
        return await self._find(query, limit)

    async def mark_orphan(self, rid: str, delete_after: datetime) -> None:
        """The file is gone: delete this replica after ``delete_after``."""
        check_leadership()
        await self.coll.update_one(
            {"_id": rid, "deleteAfter": None}, {"$set": {"deleteAfter": delete_after}}
        )

    async def clear_orphan(self, rid: str) -> None:
        """The file is back (same name): keep the replica."""
        check_leadership()
        await self.coll.update_one({"_id": rid}, {"$set": {"deleteAfter": None}})

    async def due_for_delete(self, now: datetime, limit: int) -> list[FileReplica]:
        """Orphaned replicas whose time has come."""
        return await self._find({"deleteAfter": {"$lte": now}}, limit)

    async def unhashed_copies(self, limit: int) -> list[FileReplica]:
        """Live ``copied`` replicas never hashed (found already present)."""
        return await self._find(
            {"state": ReplicaState.COPIED.value, "sha256": None, "deleteAfter": None},
            limit,
        )

    async def in_storage(
        self,
        storage_id: str,
        *,
        after: str | None,
        oid: UUID | None,
        limit: int,
    ) -> list[FileReplica]:
        """Live replicas in one bucket, in ``_id`` order (for checks)."""
        query: dict[str, Any] = {"storageId": storage_id, "deleteAfter": None}
        if after is not None:
            query["_id"] = {"$gt": after}
        if oid is not None:
            query["oid"] = oid
        return await self._find(query, limit)

    async def remove(self, rid: str) -> None:
        """Forget a replica (its object was deleted)."""
        await self.coll.delete_one({"_id": rid})

    async def count(self, storage_id: str, *, oid: UUID | None = None) -> int:
        """Live replicas in a bucket."""
        query: dict[str, Any] = {"storageId": storage_id, "deleteAfter": None}
        if oid is not None:
            query["oid"] = oid
        return await self.coll.count_documents(query)

    async def recount_bytes(self, backends: AsyncIOMotorCollection) -> dict[str, int]:
        """Set ``replicaBytes`` of every bucket from the replica records."""
        totals: dict[str, int] = {}
        pipeline: list[dict[str, Any]] = [
            {
                "$match": {
                    "state": {
                        "$in": [ReplicaState.COPIED.value, ReplicaState.VERIFIED.value]
                    }
                }
            },
            {"$group": {"_id": "$storageId", "bytes": {"$sum": "$size"}}},
        ]
        async for row in self.coll.aggregate(pipeline):
            totals[row["_id"]] = int(row["bytes"])
        async for doc in backends.find({}, {"_id": 1}):
            check_leadership()
            await backends.update_one(
                {"_id": doc["_id"]},
                {"$set": {"replicaBytes": totals.get(doc["_id"], 0)}},
            )
        return totals
