"""Uploads in progress per bucket: ``sd_storage_inflight`` (1B).

Closes the race between deleting a bucket record and an upload into it. An
upload registers here before it reads the record's ``deletingAt`` mark; a
delete sets the mark before it looks here. One of the two always sees the
other. A finished upload stays registered for WRITE_GRACE, which covers the
file record its caller writes right after.

This module must not import the registry (the registry imports it).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

from motor.motor_asyncio import AsyncIOMotorCollection, AsyncIOMotorDatabase

from ..utils import dt_now
from .storage_select import StorageSelectionError

INFLIGHT_COLLECTION = "sd_storage_inflight"
BACKENDS_COLLECTION = "sd_storage_backends"
# a crashed process's entry disappears after this (TTL index on expiresAt)
INFLIGHT_TTL = timedelta(hours=12)
WRITE_GRACE = timedelta(minutes=2)
# a delete mark older than this belongs to a delete that died
DELETE_MARK_STALE = timedelta(minutes=2)


class InflightWrites:
    """Register uploads; tell deletes whether any is in progress."""

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        backends: AsyncIOMotorCollection | None = None,
        clock=dt_now,
    ):
        self.coll = mdb[INFLIGHT_COLLECTION]
        self.backends = backends if backends is not None else mdb[BACKENDS_COLLECTION]
        self.clock = clock

    @asynccontextmanager
    async def writing(self, storage_id: str) -> AsyncIterator[None]:
        """Around one upload into ``storage_id``. Raises
        StorageSelectionError("storage_unavailable") if the bucket record is
        gone or being deleted."""
        entry_id = uuid4().hex
        now = self.clock()
        await self.coll.insert_one(
            {
                "_id": entry_id,
                "storageId": storage_id,
                "startedAt": now,
                "expiresAt": now + INFLIGHT_TTL,
            }
        )
        admitted = False
        try:
            doc = await self.backends.find_one({"_id": storage_id}, {"deletingAt": 1})
            marked = doc.get("deletingAt") if doc else None
            if doc is None or (marked and marked > now - DELETE_MARK_STALE):
                raise StorageSelectionError("storage_unavailable")
            admitted = True
            yield
        finally:
            if admitted:
                await self.coll.update_one(
                    {"_id": entry_id},
                    {"$set": {"expiresAt": self.clock() + WRITE_GRACE}},
                )
            else:
                await self.coll.delete_one({"_id": entry_id})

    async def busy(self, storage_id: str) -> bool:
        """Is an upload into ``storage_id`` running (or just finished)?"""
        return bool(
            await self.coll.find_one(
                {"storageId": storage_id, "expiresAt": {"$gt": self.clock()}},
                {"_id": 1},
            )
        )
