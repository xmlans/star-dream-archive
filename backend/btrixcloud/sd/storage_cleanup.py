"""Delayed deletes ``sd_pending_deletes`` (design 2.5, 2.9).

Objects whose file record moved elsewhere (a migration, a browser profile
committed to another bucket) are deleted after a delay. Before deleting, the
worker checks that the record does not point at the object again and, for
profiles, that no running or waiting crawl will still load it.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..models import RUNNING_AND_WAITING_STATES
from ..utils import dt_now
from .file_catalog import FileRef, find_in_doc
from .storage_io import delete_object, describe_error
from .storage_registry import StorageRegistry
from .worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

PENDING_COLLECTION = "sd_pending_deletes"
POSTPONE = timedelta(hours=1)


@dataclass
class CleanupResult:
    """What one ``process_due`` round did."""

    deleted: int = 0
    dropped: int = 0
    postponed: int = 0
    failed: int = 0


class PendingDeletes:
    """Reads and writes ``sd_pending_deletes``."""

    def __init__(self, mdb: AsyncIOMotorDatabase, clock=dt_now):
        self.mdb = mdb
        self.coll = mdb[PENDING_COLLECTION]
        self.clock = clock

    # pylint: disable=too-many-arguments
    async def schedule(
        self,
        storage_id: str,
        filename: str,
        *,
        ref: FileRef,
        not_before: datetime,
        reason: str,
        size: int = 0,
        op_id: UUID | None = None,
        profile_id: UUID | None = None,
        preserve_later: bool = False,
    ) -> None:
        """Delete ``filename`` from ``storage_id`` after ``not_before``."""
        check_leadership()
        key = {"_id": f"{storage_id}/{filename}"}
        fields = {
            "storageId": storage_id,
            "filename": filename,
            "ref": ref.to_doc(),
            "notBefore": not_before,
            "reason": reason,
            "size": size,
            "opId": op_id,
            "profileId": profile_id,
            "created": self.clock(),
            "revision": uuid4().hex,
            "attempts": 0,
            "lastError": None,
        }
        if preserve_later:
            # A replay must not take over a worker's claim or undo its backoff.
            await self.coll.update_one(
                key,
                [
                    {
                        "$replaceWith": {
                            "$cond": [
                                {"$gte": ["$notBefore", not_before]},
                                "$$ROOT",
                                {"$literal": {**key, **fields}},
                            ]
                        }
                    }
                ],
                upsert=True,
            )
        else:
            await self.coll.update_one(key, {"$set": fields}, upsert=True)

    async def _profile_in_use(self, profile_id: UUID) -> bool:
        return bool(
            await self.mdb["crawls"].find_one(
                {
                    "profileid": profile_id,
                    "state": {"$in": list(RUNNING_AND_WAITING_STATES)},
                },
                {"_id": 1},
            )
        )

    async def _postpone(self, doc: dict[str, Any], now: datetime, reason: str) -> None:
        await self.coll.update_one(
            {"_id": doc["_id"], "revision": doc["revision"]},
            {
                "$set": {"notBefore": now + POSTPONE, "lastError": reason},
                "$inc": {"attempts": 1},
            },
        )

    async def process_due(
        self, registry: StorageRegistry, *, limit: int = 100
    ) -> CleanupResult:
        """Delete objects whose time has come (at most ``limit``)."""
        result = CleanupResult()
        now = self.clock()
        docs = (
            await self.coll.find({"notBefore": {"$lte": now}})
            .sort("notBefore", 1)
            .limit(limit)
            .to_list(limit)
        )
        for doc in docs:
            # Claim one schedule at a time. On cancellation it becomes due
            # again later. A new schedule for this key has a new revision.
            check_leadership()
            claim = {"_id": doc["_id"], "revision": uuid4().hex}
            result_claim = await self.coll.update_one(
                {
                    "_id": doc["_id"],
                    "revision": doc.get("revision"),
                    "notBefore": doc["notBefore"],
                },
                {"$set": {"revision": claim["revision"], "notBefore": now + POSTPONE}},
            )
            if not result_claim.matched_count:
                continue
            doc.update(claim)
            storage_id, filename = doc["storageId"], doc["filename"]
            entry = await find_in_doc(self.mdb, FileRef.from_doc(doc["ref"]), filename)
            if entry and entry.storage_name == storage_id:
                # the record points at this object again: keep it
                await self.coll.delete_one(claim)
                result.dropped += 1
                continue
            if doc.get("profileId") and await self._profile_in_use(doc["profileId"]):
                await self._postpone(doc, now, "profile_in_use")
                result.postponed += 1
                continue
            storage = registry.get_s3_storage(storage_id)
            if storage is None:
                if await registry.get_optional(storage_id) is None:
                    await self.coll.delete_one(claim)
                    result.dropped += 1
                else:
                    await self._postpone(doc, now, "storage_unavailable")
                    result.postponed += 1
                continue
            if not await self.coll.find_one(claim, {"_id": 1}):
                continue
            check_leadership()
            try:
                await delete_object(storage, filename)
            # pylint: disable=broad-exception-caught
            except Exception as exc:
                await self._postpone(doc, now, describe_error(exc))
                result.failed += 1
                continue
            await self.coll.delete_one(claim)
            result.deleted += 1
            logger.info(
                "sd_pending_delete_done",
                storage_id=storage_id,
                filename=filename,
                reason=doc.get("reason"),
            )
        return result
