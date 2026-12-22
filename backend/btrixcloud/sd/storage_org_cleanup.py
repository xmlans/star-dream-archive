"""Delete ``<oid>/`` in every registry bucket after an org is deleted (1B).

Upstream deletes an org's files one by one, then runs rclone jobs on
``<oid>/`` in the Helm default primary and default replicas only. Buckets
added in the registry would keep what was never a file record (logs,
partial uploads). Org deletion schedules an entry here; the worker deletes
the prefix in every registry bucket once the org document is gone.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import dt_now
from .file_catalog import MEDIA_FILES
from .storage_io import delete_prefix, describe_error
from .storage_models import StorageHealth
from .storage_registry import StorageRegistry
from .worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

ORG_CLEANUP_COLLECTION = "sd_org_cleanups"
ORG_CLEANUP_DELAY = timedelta(hours=1)
RETRY_AFTER = timedelta(hours=1)


class OrgPrefixCleanup:
    """Reads and writes ``sd_org_cleanups``."""

    def __init__(self, mdb: AsyncIOMotorDatabase, clock=dt_now):
        self.mdb = mdb
        self.coll = mdb[ORG_CLEANUP_COLLECTION]
        self.clock = clock

    async def schedule(self, oid: UUID) -> None:
        """Clean ``<oid>/`` everywhere once the org is gone."""
        now = self.clock()
        await self.coll.update_one(
            {"_id": oid},
            {
                "$set": {
                    "notBefore": now + ORG_CLEANUP_DELAY,
                    "revision": uuid4().hex,
                    "done": [],
                },
                "$setOnInsert": {"created": now},
            },
            upsert=True,
        )

    async def run_due(self, registry: StorageRegistry, *, limit: int = 10) -> int:
        """Clean due prefixes; returns how many bucket prefixes were cleaned."""
        now = self.clock()
        cleaned = 0
        docs = await self.coll.find({"notBefore": {"$lte": now}}).to_list(limit)
        storage_ids = sorted(
            [doc["_id"] async for doc in registry.coll.find({}, {"_id": 1})]
        )
        for doc in docs:
            oid = doc["_id"]
            check_leadership()
            # Only the winner may advance this schedule. A crash or a
            # still-present org leaves it eligible for a later retry.
            claim = {"_id": oid, "revision": uuid4().hex}
            taken = await self.coll.update_one(
                {
                    "_id": oid,
                    "revision": doc.get("revision"),
                    "notBefore": doc["notBefore"],
                },
                {
                    "$set": {
                        "revision": claim["revision"],
                        "notBefore": now + RETRY_AFTER,
                    }
                },
            )
            if not taken.matched_count:
                continue
            if await self.mdb["organizations"].find_one({"_id": oid}, {"_id": 1}):
                continue
            # Stop new media copies and migrations before removing any prefixes.
            # Retain usage and the bucket lock until its deletion succeeds.
            check_leadership()
            await self.mdb[MEDIA_FILES].update_many(
                {"oid": oid, "storage.custom": {"$ne": True}},
                {"$set": {"retiring": True}},
            )
            remaining = [sid for sid in storage_ids if sid not in doc.get("done", [])]
            completed = await self._clean_buckets(registry, claim, remaining)
            cleaned += completed
            if completed == len(remaining):
                check_leadership()
                if not (await self.coll.delete_one(claim)).deleted_count:
                    continue
                await registry.audit.record(
                    "org.storage_cleanup",
                    str(oid),
                    details={"buckets": len(storage_ids)},
                )
        return cleaned

    async def _forget_media(
        self, registry: StorageRegistry, oid: UUID, storage_id: str
    ) -> None:
        """Forget only rows for the prefix just removed. On interruption
        the daily usage reconciliation repairs missed counter updates."""
        files = self.mdb[MEDIA_FILES]
        query = {
            "oid": oid,
            "storage.name": storage_id,
            "retiring": True,
            "filename": {"$regex": f"^{oid}/"},
        }
        totals = await files.aggregate(
            [
                {"$match": query},
                {"$group": {"_id": None, "bytes": {"$sum": "$size"}, "n": {"$sum": 1}}},
            ]
        ).to_list(length=1)
        if not totals:
            return
        check_leadership()
        result = await files.delete_many(query)
        # A worker retry must never double-decrement the counters.
        if result.deleted_count == totals[0]["n"]:
            check_leadership()
            await registry.inc_used(
                storage_id, -totals[0]["bytes"], -result.deleted_count
            )

    async def _clean_buckets(
        self, registry: StorageRegistry, claim: dict, remaining: list[str]
    ) -> int:
        oid = claim["_id"]
        completed = 0
        for storage_id in remaining:
            backend = registry.get_cached_backend(storage_id)
            storage = registry.get_s3_storage(storage_id)
            if (
                backend is None
                or storage is None
                or backend.health == StorageHealth.FAILED
            ):
                continue
            if not await self.coll.find_one(claim, {"_id": 1}):
                break
            if await self.mdb["organizations"].find_one({"_id": oid}, {"_id": 1}):
                break
            check_leadership()
            try:
                count = await delete_prefix(storage, f"{oid}/")
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "sd_org_cleanup_failed",
                    oid=str(oid),
                    storage_id=storage_id,
                    error=describe_error(exc),
                )
                continue
            check_leadership()
            if not await self.coll.find_one(claim, {"_id": 1}):
                break
            if await self.mdb["organizations"].find_one({"_id": oid}, {"_id": 1}):
                break
            await self._forget_media(registry, oid, storage_id)
            check_leadership()
            result = await self.coll.update_one(
                claim, {"$addToSet": {"done": storage_id}}
            )
            if not result.matched_count:
                break
            completed += 1
            logger.info(
                "sd_org_prefix_deleted",
                oid=str(oid),
                storage_id=storage_id,
                objects=count,
            )
        return completed
