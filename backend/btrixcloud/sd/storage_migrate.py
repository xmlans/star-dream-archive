"""Move one file to another bucket (design 2.9).

copy (streamed, SHA-256 on the way) -> check the copy -> conditional update
of the file record to the new bucket (the replay URL switch) -> drop the
cached signed URL -> move usage -> replicas now copy from the new bucket ->
delete the source after ``deleteSourceAfterDays`` (``sd_pending_deletes``).

When the record changed meanwhile (deleted, re-uploaded, moved) the copy is
removed again and the file counts as skipped.
"""

from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import dt_now
from .file_catalog import FileEntry, find_entry, find_in_doc, repoint
from .storage_cleanup import PendingDeletes
from .storage_health import PRESIGNED_COLLECTION
from .storage_io import (
    ObjectDigest,
    RateLimiter,
    copy_object,
    delete_object,
    describe_error,
    hash_object,
    head_size,
    normalize_sha256,
)
from .storage_registry import StorageRegistry
from .storage_replicas import ReplicaStore
from .storage_verify import FileCheckKind, FileChecks
from .worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

# the source bytes do not match the file record
SOURCE_PROBLEMS = ("size_mismatch", "sha256_mismatch")


class UnitOutcome(StrEnum):
    """Result of handling one file."""

    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class UnitResult:
    """Outcome, bytes handled and the error code of a failure."""

    outcome: UnitOutcome
    bytes: int = 0
    error: str | None = None


class Migrator:  # pylint: disable=too-few-public-methods
    """Moves files between registry buckets, one at a time."""

    def __init__(
        self, mdb: AsyncIOMotorDatabase, registry: StorageRegistry, *, clock=dt_now
    ):
        self.mdb = mdb
        self.registry = registry
        self.clock = clock
        self.replicas = ReplicaStore(mdb, clock=clock)
        self.checks = FileChecks(mdb, clock=clock)
        self.pending = PendingDeletes(mdb, clock=clock)

    # pylint: disable=too-many-arguments
    async def migrate(
        self,
        entry: FileEntry,
        source_id: str,
        target_id: str,
        *,
        delete_after_days: int,
        op_id: UUID | None = None,
        limiter: RateLimiter | None = None,
    ) -> UnitResult:
        """Move ``entry`` from ``source_id`` to ``target_id``."""
        src = self.registry.get_s3_storage(source_id)
        dst = self.registry.get_s3_storage(target_id)
        if src is None or dst is None:
            return UnitResult(UnitOutcome.FAILED, error="storage_unavailable")

        current = await find_entry(self.mdb, entry.ref, entry.filename)
        if (
            current is None
            or current != entry
            or current.storage_name != source_id
            or source_id == target_id
        ):
            return UnitResult(UnitOutcome.SKIPPED)

        copied = False
        try:
            existing = await head_size(dst, current.filename)
            check_leadership()
            if existing is None:
                digest = await copy_object(src, dst, current.filename, limiter=limiter)
                copied = True
                error = await self._verify_copy(current, dst, digest)
            else:
                error = await self._verify_existing(
                    current, src, dst, existing, limiter
                )
        # pylint: disable=broad-exception-caught
        except Exception as exc:
            if copied:
                await self._discard(dst, current, target_id)
            return UnitResult(UnitOutcome.FAILED, error=describe_error(exc))

        check_leadership()
        if error:
            if copied:
                await self._discard(dst, current, target_id)
            if error in SOURCE_PROBLEMS:
                await self.checks.record(
                    source_id,
                    current.filename,
                    FileCheckKind.DEEP,
                    ok=False,
                    error=error,
                    size=current.size,
                    oid=current.oid,
                    ref=current.ref,
                )
            return UnitResult(UnitOutcome.FAILED, error=error)

        if not await repoint(self.mdb, current, source_id, target_id):
            if copied:
                await self._discard(dst, current, target_id)
            return UnitResult(UnitOutcome.SKIPPED)

        await self._after_switch(
            current, source_id, target_id, delete_after_days, op_id
        )
        return UnitResult(UnitOutcome.DONE, bytes=current.size)

    async def _verify_existing(
        self,
        entry: FileEntry,
        src: Any,
        dst: Any,
        size: int,
        limiter: RateLimiter | None,
    ) -> str | None:
        """Reuse a complete copy from an interrupted attempt only after verification."""
        if size != entry.size:
            return "target_size_mismatch"
        digest = await hash_object(src, entry.filename, limiter=limiter)
        error = await self._verify_copy(entry, dst, digest)
        # _verify_copy already reads the target for files without a SHA-256.
        if not error and normalize_sha256(entry.hash):
            stored = await hash_object(dst, entry.filename, limiter=limiter)
            if stored != digest:
                return "target_sha256_mismatch"
        return error

    async def _verify_copy(
        self, entry: FileEntry, dst: Any, digest: ObjectDigest
    ) -> str | None:
        if digest.size != entry.size:
            return "size_mismatch"
        expected = normalize_sha256(entry.hash)
        if expected is None:
            # no SHA-256 on record: compare the copy with what was read
            again = await hash_object(dst, entry.filename)
            if again.sha256 != digest.sha256:
                return "target_sha256_mismatch"
        elif digest.sha256 != expected:
            return "sha256_mismatch"
        if await head_size(dst, entry.filename) != entry.size:
            return "target_size_mismatch"
        return None

    async def _discard(self, dst: Any, entry: FileEntry, target_id: str) -> None:
        """Remove our copy unless the record already points at it."""
        current = await find_in_doc(self.mdb, entry.ref, entry.filename)
        if current and current.storage_name == target_id:
            return
        check_leadership()
        with suppress(Exception):
            await delete_object(dst, entry.filename)

    # pylint: disable=too-many-arguments
    async def _after_switch(
        self,
        entry: FileEntry,
        source_id: str,
        target_id: str,
        delete_after_days: int,
        op_id: UUID | None,
    ) -> None:
        filename = entry.filename
        check_leadership()
        await self.mdb[PRESIGNED_COLLECTION].delete_one({"_id": filename})
        await self.registry.inc_used(source_id, -entry.size, -1)
        await self.registry.inc_used(target_id, entry.size, 1)
        await self.replicas.move_source(filename, source_id, target_id)
        await self.checks.forget(source_id, filename)
        await self.pending.schedule(
            source_id,
            filename,
            ref=entry.ref,
            not_before=self.clock() + timedelta(days=delete_after_days),
            reason="migrated",
            size=entry.size,
            op_id=op_id,
            # a running crawl may still be loading the old profile object
            profile_id=entry.ref.doc_id if entry.ref.collection == "profiles" else None,
        )
        logger.info(
            "sd_file_migrated",
            filename=filename,
            source=source_id,
            target=target_id,
            size=entry.size,
        )
