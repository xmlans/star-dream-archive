"""Runs storage jobs in the worker (design 2.9, 2.10).

Jobs are worked on oldest first. Progress is saved after every file record
document (cursor, counts, errors), and the job state is read back at the same
time, so pausing or canceling takes effect after the current document.
"""

import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import structlog
import pymongo
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import dt_now
from .file_catalog import (
    CatalogCursor,
    FileEntry,
    FileRef,
    count_files,
    find_in_doc,
    iter_docs,
    ref_points_to,
)
from .settings import SettingsStore
from .storage_io import MIB, RateLimiter
from .storage_migrate import Migrator, UnitOutcome, UnitResult
from .storage_models import StorageHealth, StorageRole, StorageStatus
from .storage_ops_models import (
    MAX_OP_ERRORS,
    OPS_COLLECTION,
    StorageOp,
    StorageOpError,
    StorageOpState,
    StorageOpType,
)
from .storage_registry import StorageRegistry
from .storage_replicas import FileReplica, ReplicaState
from .storage_verify import FileCheckKind, deep_check, quick_check
from .worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

REPLICA_PAGE = 50
RUNNING = StorageOpState.RUNNING.value


class StorageOpsRunner:  # pylint: disable=too-few-public-methods
    """Works on queued and running storage jobs."""

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        registry: StorageRegistry,
        settings: SettingsStore,
        *,
        clock: Callable[[], datetime] = dt_now,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.mdb = mdb
        self.coll = mdb[OPS_COLLECTION]
        self.registry = registry
        self.settings = settings
        self.clock = clock
        self.monotonic = monotonic
        self.migrator = Migrator(mdb, registry, clock=clock)

    async def run_slice(self, budget_seconds: float = 50.0) -> int:
        """Work until ``budget_seconds`` have passed; returns files handled."""
        deadline = self.monotonic() + budget_seconds
        await self.registry.refresh()
        docs = (
            await self.coll.find(
                {"state": {"$in": [StorageOpState.QUEUED.value, RUNNING]}}
            )
            .sort("created", 1)
            .to_list(100)
        )
        handled = 0
        for doc in docs:
            check_leadership()
            handled += await self._run(StorageOp.from_doc(doc), deadline)
            if self.monotonic() > deadline:
                break
        return handled

    # ---- job level --------------------------------------------------------------

    def _is_replica_bucket(self, storage_id: str) -> bool:
        backend = self.registry.get_cached_backend(storage_id)
        return backend is not None and backend.role == StorageRole.REPLICA

    async def _count(self, op: StorageOp) -> int:
        if op.type == StorageOpType.VERIFY and self._is_replica_bucket(op.source):
            return await self.migrator.replicas.count(op.source, oid=op.orgId)
        count, _ = await count_files(self.mdb, storage_id=op.source, oid=op.orgId)
        return count

    async def _start(self, op: StorageOp) -> StorageOp | None:
        now = self.clock()
        values: dict[str, Any] = {"state": RUNNING, "modified": now}
        if op.started is None:
            values["started"] = now
            values["counts.total"] = await self._count(op)
        check_leadership()
        doc = await self.coll.find_one_and_update(
            {"_id": op.id, "state": StorageOpState.QUEUED.value},
            {"$set": values},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        return StorageOp.from_doc(doc) if doc else None

    def _blocked_reason(self, op: StorageOp) -> str | None:
        source = self.registry.get_cached_backend(op.source)
        if source is None or self.registry.get_s3_storage(op.source) is None:
            return "source_unavailable"
        if source.health == StorageHealth.FAILED:
            return "source_failed"
        if op.type == StorageOpType.MIGRATE:
            target = self.registry.get_cached_backend(op.target or "")
            if (
                target is None
                or self.registry.get_s3_storage(target.id) is None
                or target.role != StorageRole.POOL
                or target.status != StorageStatus.ACTIVE
                or target.health == StorageHealth.FAILED
            ):
                return "target_unavailable"
        return None

    async def _run(self, op: StorageOp, deadline: float) -> int:
        if op.state == StorageOpState.QUEUED:
            started = await self._start(op)
            if started is None:
                return 0  # paused or canceled meanwhile
            op = started
        blocked = self._blocked_reason(op)
        if blocked != op.blockedReason:
            await self.coll.update_one(
                {"_id": op.id, "state": RUNNING, "cursor": op.cursor},
                {"$set": {"blockedReason": blocked, "modified": self.clock()}},
            )
        if blocked:
            return 0
        storage = (await self.settings.get_system()).storage
        limiter = None
        if op.kind == FileCheckKind.DEEP:
            limiter = RateLimiter(storage.deepCheckMaxMBps * MIB)
        if op.type == StorageOpType.VERIFY and self._is_replica_bucket(op.source):
            return await self._run_replicas(op, deadline, limiter)
        return await self._run_catalog(op, deadline, limiter)

    async def _save(
        self,
        op: StorageOp,
        cursor: dict[str, Any],
        results: list[tuple[str, UnitResult]],
    ) -> str | None:
        """Store progress; returns the job state as it is now."""
        now = self.clock()
        inc: dict[str, int] = {}
        errors = []
        for filename, result in results:
            key = f"counts.{result.outcome.value}"
            inc[key] = inc.get(key, 0) + 1
            if result.bytes:
                inc["counts.bytes"] = inc.get("counts.bytes", 0) + result.bytes
            if result.outcome == UnitOutcome.FAILED:
                errors.append(
                    StorageOpError(
                        filename=filename, error=result.error or "error", at=now
                    ).model_dump()
                )
        update: dict[str, Any] = {"$set": {"cursor": cursor, "modified": now}}
        if inc:
            update["$inc"] = inc
        if errors:
            update["$push"] = {"errors": {"$each": errors, "$slice": -MAX_OP_ERRORS}}
        # Atomically advance from the snapshot we actually processed. A
        # delayed worker must not count the same batch twice or rewind it.
        check_leadership()
        doc = await self.coll.find_one_and_update(
            {
                "_id": op.id,
                "cursor": op.cursor,
                "state": {"$in": [RUNNING, StorageOpState.PAUSED.value]},
            },
            update,
            projection={"state": 1},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if doc:
            op.cursor = cursor
            return doc["state"]
        return None

    async def _finish(self, op: StorageOp) -> None:
        now = self.clock()
        doc = await self.coll.find_one({"_id": op.id}, {"counts": 1, "state": 1})
        if not doc or doc["state"] != RUNNING:
            return
        failed = doc.get("counts", {}).get("failed", 0)
        state = StorageOpState.FAILED if failed else StorageOpState.COMPLETE
        check_leadership()
        result = await self.coll.update_one(
            {"_id": op.id, "state": RUNNING, "cursor": op.cursor},
            {
                "$set": {
                    "state": state.value,
                    "finished": now,
                    "modified": now,
                    "cursor": None,
                    "blockedReason": None,
                },
                "$unset": {"activeKey": ""},
            },
        )
        if not result.matched_count:
            return
        logger.info(
            "sd_storage_op_finished",
            op_id=str(op.id),
            type=op.type.value,
            source=op.source,
            target=op.target,
            state=state.value,
            failed=failed,
        )

    # ---- file records -------------------------------------------------------------

    async def _run_catalog(
        self, op: StorageOp, deadline: float, limiter: RateLimiter | None
    ) -> int:
        handled = 0
        async for cursor, entries in iter_docs(
            self.mdb,
            storage_id=op.source,
            oid=op.orgId,
            after=CatalogCursor.from_doc(op.cursor),
        ):
            results = [
                (entry.filename, await self._handle(op, entry, limiter))
                for entry in entries
            ]
            handled += len(results)
            state = await self._save(op, cursor.to_doc(), results)
            if state != RUNNING or self.monotonic() > deadline:
                return handled
        await self._finish(op)
        return handled

    async def _handle(
        self, op: StorageOp, entry: FileEntry, limiter: RateLimiter | None
    ) -> UnitResult:
        check_leadership()
        if op.type == StorageOpType.MIGRATE:
            return await self.migrator.migrate(
                entry,
                op.source,
                op.target or "",
                delete_after_days=op.deleteSourceAfterDays or 0,
                op_id=op.id,
            )
        storage = self.registry.get_s3_storage(op.source)
        if storage is None:  # the registry changed since _blocked_reason
            return UnitResult(UnitOutcome.FAILED, error="storage_unavailable")
        size = 0
        if op.kind == FileCheckKind.QUICK:
            error = await quick_check(storage, entry.filename, entry.size)
        else:
            error, digest = await deep_check(
                storage, entry.filename, entry.size, entry.hash, limiter=limiter
            )
            size = digest.size if digest else 0
        if error and not await ref_points_to(
            self.mdb, entry.ref, entry.filename, op.source
        ):
            return UnitResult(UnitOutcome.SKIPPED)  # deleted or moved meanwhile
        await self.migrator.checks.record(
            op.source,
            entry.filename,
            op.kind or FileCheckKind.QUICK,
            ok=error is None,
            error=error,
            size=entry.size,
            oid=entry.oid,
            ref=entry.ref,
        )
        if error:
            return UnitResult(UnitOutcome.FAILED, bytes=size, error=error)
        return UnitResult(UnitOutcome.DONE, bytes=size)

    # ---- replica records --------------------------------------------------------------

    async def _run_replicas(
        self, op: StorageOp, deadline: float, limiter: RateLimiter | None
    ) -> int:
        after = (op.cursor or {}).get("replicaAfter")
        handled = 0
        while True:
            batch = await self.migrator.replicas.in_storage(
                op.source, after=after, oid=op.orgId, limit=REPLICA_PAGE
            )
            if not batch:
                break
            for replica in batch:
                check_leadership()
                result = await self._check_replica(op, replica, limiter)
                handled += 1
                state = await self._save(
                    op, {"replicaAfter": replica.id}, [(replica.filename, result)]
                )
                if state != RUNNING or self.monotonic() > deadline:
                    return handled
            after = batch[-1].id
        await self._finish(op)
        return handled

    async def _check_replica(
        self, op: StorageOp, replica: FileReplica, limiter: RateLimiter | None
    ) -> UnitResult:
        storage = self.registry.get_s3_storage(op.source)
        if storage is None:  # the registry changed since _blocked_reason
            return UnitResult(UnitOutcome.FAILED, error="storage_unavailable")
        size = 0
        sha256 = None
        if op.kind == FileCheckKind.QUICK:
            error = await quick_check(storage, replica.filename, replica.size)
        else:
            # A digest observed on a failed or unverified copy is never a
            # reference digest, even when the same bytes are seen twice.
            expected = (
                replica.sha256 if replica.state == ReplicaState.VERIFIED else None
            )
            if replica.ref:
                ref_entry = await find_in_doc(
                    self.mdb, FileRef.from_doc(replica.ref), replica.filename
                )
                expected = ref_entry.hash if ref_entry else None
            error, digest = await deep_check(
                storage,
                replica.filename,
                replica.size,
                expected,
                limiter=limiter,
                check_wacz=False,
            )
            size = digest.size if digest else 0
            sha256 = digest.sha256 if digest else None
        await self.migrator.checks.record(
            op.source,
            replica.filename,
            op.kind or FileCheckKind.QUICK,
            ok=error is None,
            error=error,
            size=replica.size,
            oid=replica.oid,
            ref=FileRef.from_doc(replica.ref) if replica.ref else None,
            replica=True,
        )
        if error is None:
            if op.kind == FileCheckKind.DEEP:
                await self.migrator.replicas.mark(
                    replica.id, state=ReplicaState.VERIFIED, sha256=sha256
                )
            return UnitResult(UnitOutcome.DONE, bytes=size)
        # Unknown hashes are not evidence of corruption, but such copies
        # must stay out of replay until a trusted digest becomes available.
        if error == "hash_unknown":
            await self.migrator.replicas.mark(
                replica.id, state=ReplicaState.COPIED, sha256=sha256, error=error
            )
        else:
            await self.migrator.replicas.mark(
                replica.id, state=ReplicaState.FAILED, error=error
            )
        return UnitResult(UnitOutcome.FAILED, bytes=size, error=error)
