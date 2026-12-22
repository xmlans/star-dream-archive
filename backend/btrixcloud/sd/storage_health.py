"""Bucket health from recorded checks (design 2.6).

Three failed checks in a row make a bucket ``failed``; a failed last check,
or a success after recent failures, ``degraded``; three successes in a row
(or only successes so far) ``ok``.
"""

from datetime import datetime, timedelta

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel

from .storage_models import (
    HealthLogEntry,
    ProbeResult,
    StorageBackend,
    StorageBackendOut,
    StorageHealth,
    StorageStatus,
)
from .storage_registry import StorageRegistry, StorageRegistryError
from .worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

HEALTH_LOG_LIMIT = 20
STREAK = 3
PRESIGNED_COLLECTION = "presigned_urls"


class HealthCheckOut(BaseModel):
    """Answer of POST /api/sd/storages/{id}/check-health."""

    storage: StorageBackendOut
    probe: ProbeResult


def compute_health(log: list[HealthLogEntry]) -> StorageHealth:
    """Health from the check history (oldest first)."""
    if not log:
        return StorageHealth.UNKNOWN
    recent = log[-STREAK:]
    if len(recent) == STREAK and not any(entry.ok for entry in recent):
        return StorageHealth.FAILED
    if all(entry.ok for entry in recent):
        return StorageHealth.OK
    return StorageHealth.DEGRADED


def health_due(backend: StorageBackend, interval_minutes: int, now: datetime) -> bool:
    """Is a scheduled check due? Disabled buckets are never checked."""
    if backend.status == StorageStatus.DISABLED:
        return False
    if not backend.healthLog:
        return True
    return now - backend.healthLog[-1].at >= timedelta(minutes=interval_minutes)


async def clear_presigned(mdb: AsyncIOMotorDatabase, storage_id: str) -> int:
    """Forget signed URLs made with ``storage_id`` (and those signed before
    1B, whose bucket is not recorded), so the next replay signs again."""
    res = await mdb[PRESIGNED_COLLECTION].delete_many(
        {"$or": [{"storage": storage_id}, {"storage": {"$exists": False}}]}
    )
    return res.deleted_count


async def record_health(
    registry: StorageRegistry, storage_id: str, entry: HealthLogEntry
) -> StorageHealth:
    """Append a check result and update ``health``; returns the new health."""
    # The API and worker can finish probes concurrently. Publish the log and
    # its derived status together, retrying if another probe won the race.
    while True:
        doc = await registry.coll.find_one(
            {"_id": storage_id}, {"healthLog": 1, "health": 1}
        )
        if not doc:
            raise StorageRegistryError("storage_not_found", 404)
        log = [HealthLogEntry.model_validate(raw) for raw in doc.get("healthLog", [])]
        health = compute_health([*log, entry])
        check_leadership()
        result = await registry.coll.update_one(
            {"_id": storage_id, "healthLog": doc.get("healthLog")},
            {
                "$push": {
                    "healthLog": {
                        "$each": [entry.model_dump()],
                        "$slice": -HEALTH_LOG_LIMIT,
                    }
                },
                "$set": {"health": health.value},
            },
        )
        if result.matched_count:
            break
    previous = doc.get("health", StorageHealth.UNKNOWN.value)
    if health.value != previous:
        logger.warning(
            "sd_storage_health_changed",
            storage_id=storage_id,
            health=health.value,
            previous=previous,
            error=entry.error,
            unstructured_message=(
                f"Storage {storage_id} health {previous} -> {health.value}"
            ),
        )
        await registry.refresh()
    if health == StorageHealth.FAILED:
        await clear_presigned(registry.mdb, storage_id)
    return health
