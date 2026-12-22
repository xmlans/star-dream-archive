"""Replica copies (design 2.8), run by the worker.

Each round (``run_slice``):

1. orphans: replicas whose file is gone get ``deleteAfter``
   (REPLICA_DELETION_DELAY_DAYS later); due ones are deleted;
2. copies: walk all file records from the saved cursor and copy each file to
   the replica buckets it is missing from. An object already there with the
   right size (copied by upstream's rclone job) is only recorded;
3. hashing: ``copied`` replicas never hashed are read and become
   ``verified`` when the SHA-256 matches.

A new pass over all records starts at most every ``rescan_seconds``.
"""

import os
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import dt_now
from .file_catalog import CatalogCursor, FileEntry, FileRef, find_in_doc, iter_docs
from .settings import SettingsStore
from .storage_io import (
    MIB,
    ObjectDigest,
    RateLimiter,
    copy_object,
    delete_object,
    describe_error,
    head_size,
    normalize_sha256,
)
from .storage_models import StorageBackend, StorageHealth, StorageRole, StorageStatus
from .storage_registry import StorageRegistry
from .storage_replicas import FileReplica, ReplicaState, ReplicaStore
from .storage_verify import FileCheckKind, FileChecks, deep_check
from .worker_jobs import check_leadership, load_state, save_state

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

STATE_KEY = "replication"
SAVE_EVERY_DOCS = 50
GC_BATCH = 200
DELETE_BATCH = 100
HASH_BATCH = 20
DEFAULT_RESCAN_SECONDS = 600.0
# the source itself is bad: copying again cannot help
PERMANENT_ERRORS = ("source_sha256_mismatch", "source_size_mismatch")


@dataclass
class ReplicationStats:  # pylint: disable=too-many-instance-attributes
    """What one round did."""

    copied: int = 0
    found: int = 0
    failed: int = 0
    skipped: int = 0
    orphaned: int = 0
    deleted: int = 0
    verified: int = 0
    passes_finished: int = 0


def eligible_targets(backends: list[StorageBackend]) -> list[StorageBackend]:
    """Replica buckets that take new copies, best first."""
    return sorted(
        (
            b
            for b in backends
            if b.role == StorageRole.REPLICA
            and b.status == StorageStatus.ACTIVE
            and b.health != StorageHealth.FAILED
        ),
        key=lambda b: (-b.priority, b.id),
    )


def missing_targets(
    entry: FileEntry,
    replicas: list[FileReplica],
    targets: list[StorageBackend],
    replica_count: int | str,
) -> list[StorageBackend]:
    """Buckets (from ``targets``, in order) that should get a copy now."""
    if replica_count == 0 or not targets:
        return []
    have = {
        r.storageId
        for r in replicas
        if r.deleteAfter is None
        and (
            r.state in (ReplicaState.COPIED, ReplicaState.VERIFIED)
            or (r.state == ReplicaState.FAILED and r.error in PERMANENT_ERRORS)
        )
    }
    candidates = [b for b in targets if b.id != entry.storage_name and b.id not in have]
    if replica_count == "all":
        return candidates
    return candidates[: max(int(replica_count) - len(have), 0)]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


class Replicator:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """Keeps ``replicaCount`` copies of every file (design 2.8)."""

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        registry: StorageRegistry,
        settings: SettingsStore,
        *,
        clock: Callable[[], datetime] = dt_now,
        monotonic: Callable[[], float] = time.monotonic,
        rescan_seconds: float | None = None,
        deletion_delay_days: float | None = None,
    ):
        self.mdb = mdb
        self.registry = registry
        self.settings = settings
        self.clock = clock
        self.monotonic = monotonic
        self.replicas = ReplicaStore(mdb, clock=clock)
        self.checks = FileChecks(mdb, clock=clock)
        self.rescan_seconds = (
            rescan_seconds
            if rescan_seconds is not None
            else _env_float("SD_REPLICATION_RESCAN_SECONDS", DEFAULT_RESCAN_SECONDS)
        )
        days = (
            deletion_delay_days
            if deletion_delay_days is not None
            else _env_float("REPLICA_DELETION_DELAY_DAYS", 0)
        )
        self.deletion_delay = timedelta(days=days)

    async def run_slice(self, budget_seconds: float = 50.0) -> ReplicationStats:
        """One round; stops starting new work after ``budget_seconds``."""
        stats = ReplicationStats()
        deadline = self.monotonic() + budget_seconds
        await self.registry.refresh()
        state = await load_state(self.mdb, STATE_KEY)
        await self._collect_garbage(state, stats, deadline)

        storage = (await self.settings.get_system()).storage
        targets = [
            b
            for b in eligible_targets(self.registry.cached_backends())
            if self.registry.get_s3_storage(b.id)
        ]
        if storage.replicaCount != 0 and targets:
            await self._copy_pass(state, stats, deadline, targets, storage.replicaCount)
        await self._hash_copies(stats, deadline, storage.deepCheckMaxMBps)
        if stats.copied or stats.failed or stats.deleted or stats.orphaned:
            logger.info("sd_replication_round", **stats.__dict__)
        return stats

    def _readable(self, storage_id: str) -> Any:
        backend = self.registry.get_cached_backend(storage_id)
        if backend is None or backend.health == StorageHealth.FAILED:
            return None
        return self.registry.get_s3_storage(storage_id)

    # ---- 1. orphans ---------------------------------------------------------

    async def _collect_garbage(
        self, state: dict[str, Any], stats: ReplicationStats, deadline: float
    ) -> None:
        now = self.clock()
        batch = await self.replicas.live_batch(state.get("gcAfter"), GC_BATCH)
        for replica in batch:
            check_leadership()
            if not replica.ref:
                continue
            ref = FileRef.from_doc(replica.ref)
            found = await find_in_doc(self.mdb, ref, replica.filename)
            if found is None:
                await self.replicas.mark_orphan(replica.id, now + self.deletion_delay)
                stats.orphaned += 1
            elif found.ref != ref:
                check_leadership()
                await self.replicas.coll.update_one(
                    {"_id": replica.id, "ref": replica.ref},
                    {"$set": {"ref": found.ref.to_doc()}},
                )
        next_after = batch[-1].id if len(batch) == GC_BATCH else None
        await save_state(self.mdb, STATE_KEY, {"gcAfter": next_after})

        for replica in await self.replicas.due_for_delete(now, DELETE_BATCH):
            if self.monotonic() > deadline:
                return
            if not replica.ref:
                continue
            if await find_in_doc(
                self.mdb, FileRef.from_doc(replica.ref), replica.filename
            ):
                await self.replicas.clear_orphan(replica.id)  # the file is back
                continue
            storage = self.registry.get_s3_storage(replica.storageId)
            if storage is None:
                continue
            # Another pass may already have restored or replaced this record.
            orphan = {
                "_id": replica.id,
                "deleteAfter": replica.deleteAfter,
                "ref": replica.ref,
            }
            if not await self.replicas.coll.find_one(orphan, {"_id": 1}):
                continue
            check_leadership()
            try:
                await delete_object(storage, replica.filename)
            # pylint: disable=broad-exception-caught
            except Exception as exc:
                logger.warning(
                    "sd_replica_delete_failed",
                    storage_id=replica.storageId,
                    filename=replica.filename,
                    error=describe_error(exc),
                )
                continue
            check_leadership()
            await self.replicas.coll.delete_one(orphan)
            stats.deleted += 1

    # ---- 2. copies ------------------------------------------------------------

    # pylint: disable=too-many-arguments
    async def _copy_pass(
        self,
        state: dict[str, Any],
        stats: ReplicationStats,
        deadline: float,
        targets: list[StorageBackend],
        replica_count: int | str,
    ) -> None:
        now = self.clock()
        cursor_doc = state.get("cursor")
        if cursor_doc is None:
            finished = state.get("passFinishedAt")
            if finished and (now - finished).total_seconds() < self.rescan_seconds:
                return
            cursor_doc = CatalogCursor().to_doc()
            await save_state(
                self.mdb, STATE_KEY, {"cursor": cursor_doc, "passStartedAt": now}
            )

        done = 0
        async for cursor, entries in iter_docs(
            self.mdb, after=CatalogCursor.from_doc(cursor_doc)
        ):
            for entry in entries:
                await self._replicate(entry, targets, replica_count, stats)
            done += 1
            out_of_time = self.monotonic() > deadline
            if out_of_time or done % SAVE_EVERY_DOCS == 0:
                await save_state(self.mdb, STATE_KEY, {"cursor": cursor.to_doc()})
            if out_of_time:
                return

        await save_state(
            self.mdb, STATE_KEY, {"cursor": None, "passFinishedAt": self.clock()}
        )
        stats.passes_finished += 1
        await self.replicas.recount_bytes(self.registry.coll)

    async def _replicate(
        self,
        entry: FileEntry,
        targets: list[StorageBackend],
        replica_count: int | str,
        stats: ReplicationStats,
    ) -> None:
        replicas = await self.replicas.for_filename(entry.filename)
        missing = missing_targets(entry, replicas, targets, replica_count)
        if not missing:
            return
        source = self._readable(entry.storage_name)
        if source is None:
            stats.skipped += 1
            return
        for target in missing:
            check_leadership()
            # A known hash mismatch must never be adopted again based on size.
            repair = any(
                r.storageId == target.id and r.error == "sha256_mismatch"
                for r in replicas
            )
            await self._copy_one(entry, source, target, stats, repair=repair)

    @staticmethod
    def _source_problem(entry: FileEntry, digest: ObjectDigest) -> str | None:
        if digest.size != entry.size:
            return "source_size_mismatch"
        expected = normalize_sha256(entry.hash)
        if expected and digest.sha256 != expected:
            return "source_sha256_mismatch"
        return None

    async def _copy_one(  # pylint: disable=too-many-arguments
        self,
        entry: FileEntry,
        source: Any,
        target: StorageBackend,
        stats: ReplicationStats,
        *,
        repair: bool,
    ) -> None:
        dst = self.registry.get_s3_storage(target.id)
        if dst is None:
            return
        try:
            present = None if repair else await head_size(dst, entry.filename)
        # pylint: disable=broad-exception-caught
        except Exception as exc:
            await self.replicas.record(
                entry, target.id, state=ReplicaState.FAILED, error=describe_error(exc)
            )
            stats.failed += 1
            return
        if present == entry.size:
            # already there (upstream rclone copy): hashed in step 3
            await self.replicas.record(entry, target.id, state=ReplicaState.COPIED)
            stats.found += 1
            return

        await self.replicas.record(entry, target.id, state=ReplicaState.PENDING)
        check_leadership()
        try:
            digest = await copy_object(source, dst, entry.filename)
        # pylint: disable=broad-exception-caught
        except Exception as exc:
            error = describe_error(exc)
            await self.replicas.record(
                entry, target.id, state=ReplicaState.FAILED, error=error
            )
            if error == "object_missing":
                await self._report_source(entry, FileCheckKind.QUICK, error)
            stats.failed += 1
            return

        problem = self._source_problem(entry, digest)
        if problem:
            check_leadership()
            with suppress(Exception):
                await delete_object(dst, entry.filename)
            await self.replicas.record(
                entry, target.id, state=ReplicaState.FAILED, error=problem
            )
            await self._report_source(
                entry, FileCheckKind.DEEP, problem.removeprefix("source_")
            )
            stats.failed += 1
            return

        if normalize_sha256(entry.hash):
            await self.replicas.record(
                entry, target.id, state=ReplicaState.VERIFIED, sha256=digest.sha256
            )
        else:
            await self.replicas.record(
                entry,
                target.id,
                state=ReplicaState.COPIED,
                sha256=digest.sha256,
                error="hash_unknown",
            )
        stats.copied += 1

    async def _report_source(
        self, entry: FileEntry, kind: FileCheckKind, error: str
    ) -> None:
        check_leadership()
        await self.checks.record(
            entry.storage_name,
            entry.filename,
            kind,
            ok=False,
            error=error,
            size=entry.size,
            oid=entry.oid,
            ref=entry.ref,
        )

    # ---- 3. hashing -------------------------------------------------------------

    async def _hash_copies(
        self, stats: ReplicationStats, deadline: float, max_mbps: float
    ) -> None:
        limiter = RateLimiter(max_mbps * MIB)
        for replica in await self.replicas.unhashed_copies(HASH_BATCH):
            if self.monotonic() > deadline:
                return
            storage = self.registry.get_s3_storage(replica.storageId)
            if storage is None or not replica.ref:
                continue
            entry = await find_in_doc(
                self.mdb, FileRef.from_doc(replica.ref), replica.filename
            )
            if entry is None:
                continue  # orphan: step 1 deals with it
            error, digest = await deep_check(
                storage,
                replica.filename,
                replica.size,
                entry.hash,
                limiter=limiter,
                check_wacz=False,
            )
            check_leadership()
            sha256 = digest.sha256 if digest else None
            if error is None:
                await self.replicas.mark(
                    replica.id, state=ReplicaState.VERIFIED, sha256=sha256
                )
                stats.verified += 1
            elif error == "hash_unknown":
                await self.replicas.mark(
                    replica.id, state=ReplicaState.COPIED, sha256=sha256, error=error
                )
            else:
                # a bad copy: the next pass copies the file again
                stats.failed += 1
                await self.replicas.mark(
                    replica.id, state=ReplicaState.FAILED, error=error
                )
