"""Advisory worker leases in MongoDB's sd_locks collection.

MongoDB decides expiry with $$NOW. A local monotonic deadline also bounds
how long a caller can rely on a reply, assuming stable server time and a
monotonic clock that advances during process pauses. Clock jumps, host
suspension and already dispatched writes can still cause overlapping work.

A random leaseId protects the lease document against owner reuse. It is not
a fencing token: downstream writes must be idempotent or independently
conditional. Losing a lease cannot recall an S3 request already in flight.
"""

import asyncio
import time
from collections.abc import Callable
from typing import NamedTuple
from uuid import uuid4

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReadPreference, ReturnDocument, WriteConcern
from pymongo.errors import DuplicateKeyError

LOCKS_COLLECTION = "sd_locks"


class _Grant(NamedTuple):
    lease_id: str
    deadline: float


class MongoLease:
    """One handle per worker loop. The owner is a diagnostic label.

    Call acquire() to claim, then periodically to renew. On False, exception
    or cancellation, stop the previous work before competing again. A write
    with an unknown outcome may keep the lease occupied until server expiry.
    Never share the handle between work generations or give it to child jobs.
    """

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        name: str,
        owner: str,
        ttl_seconds: float = 60.0,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        milliseconds = ttl_seconds * 1000
        if not 1 <= milliseconds < 2**63:
            raise ValueError("lease TTL must be finite and at least one millisecond")
        self.coll = mdb.get_collection(
            LOCKS_COLLECTION,
            read_preference=ReadPreference.PRIMARY,
            write_concern=WriteConcern(w="majority"),
        )
        self.name = name
        self.owner = owner
        self._ttl_ms = int(milliseconds)
        self._now = monotonic
        self._grant: _Grant | None = None
        # Last confirmed generation, kept only so that release() can delete it.
        self._last_id: str | None = None
        self._lock = asyncio.Lock()

    def remaining_seconds(self) -> float:
        """Local upper bound for scheduling renewals, not proof of ownership."""
        if self._grant is None:
            return 0.0
        return max(0.0, self._grant.deadline - self._now())

    def _held(self, lease_id: str) -> dict:
        return {
            "_id": self.name,
            "owner": self.owner,
            "leaseId": lease_id,
            "$expr": {"$gt": ["$expiresAt", "$$NOW"]},
        }

    async def _write(self, lease_id: str, *, renewing: bool) -> bool:
        fields = {
            "owner": {"$literal": self.owner},
            "leaseId": lease_id,
            "renewedAt": "$$NOW",
            "expiresAt": {"$add": ["$$NOW", self._ttl_ms]},
        }
        if renewing:
            # Never upsert or revive an expired generation on renewal.
            doc = await self.coll.find_one_and_update(
                self._held(lease_id),
                [{"$set": fields}],
                return_document=ReturnDocument.AFTER,
            )
        else:
            # MongoDB disallows $expr in an upsert filter. Match by _id and
            # decide atomically in the pipeline, leaving a live lease intact.
            expired = {"$lte": [{"$ifNull": ["$expiresAt", "$$NOW"]}, "$$NOW"]}
            claim = {"$mergeObjects": ["$$ROOT", fields]}
            try:
                doc = await self.coll.find_one_and_update(
                    {"_id": self.name},
                    [{"$replaceWith": {"$cond": [expired, claim, "$$ROOT"]}}],
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                )
            except DuplicateKeyError:
                # Two contenders may race to insert the first document.
                return False
        return doc is not None and doc.get("leaseId") == lease_id

    async def acquire(self) -> bool:
        """Claim or renew without silently crossing a lapse in ownership."""
        if self._lock.locked():
            raise RuntimeError("concurrent calls on one MongoLease handle")
        async with self._lock:
            started = self._now()
            deadline = started + self._ttl_ms / 1000
            previous = self._grant
            # A renewal must be confirmed before the *previous* deadline.
            cutoff = previous.deadline if previous else deadline
            lease_id = previous.lease_id if previous else uuid4().hex
            confirmed = None
            try:
                if started >= cutoff:
                    return False
                async with asyncio.timeout(cutoff - started):
                    won = await self._write(lease_id, renewing=previous is not None)
                # A paused event loop can deliver a reply before its timeout callback.
                if won and self._now() < cutoff:
                    confirmed = _Grant(lease_id, deadline)
                return confirmed is not None
            finally:
                self._grant = confirmed
                if confirmed is not None:
                    self._last_id = confirmed.lease_id

    async def release(self) -> None:
        """Forget authority first, then delete only our live generation.

        This includes a generation whose renewal was cancelled in flight, so a
        clean stop does not leave the standby waiting for expiry. A late
        renewal cannot bring it back because renewals never upsert.
        """
        async with self._lock:
            self._grant = None
            lease_id, self._last_id = self._last_id, None
            if lease_id is not None:
                await self.coll.delete_one(self._held(lease_id))

    async def current_owner(self) -> str | None:
        """Diagnostic snapshot only. A matching label does not grant ownership."""
        doc = await self.coll.find_one(
            {"_id": self.name, "$expr": {"$gt": ["$expiresAt", "$$NOW"]}},
            {"owner": 1},
        )
        return doc["owner"] if doc else None
