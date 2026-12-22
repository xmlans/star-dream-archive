"""Create, list and control storage jobs (design 2.12). The worker runs
them (``storage_ops_runner``)."""

import builtins
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pymongo
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..utils import dt_now
from .audit import AuditLog
from .storage_models import StorageHealth, StorageRole, StorageStatus
from .storage_ops_models import (
    ACTIVE_OP_STATES,
    OPS_COLLECTION,
    StorageOp,
    StorageOpIn,
    StorageOpOut,
    StorageOpState,
    StorageOpType,
    active_key,
)
from .storage_registry import StorageRegistry, StorageRegistryError
from .storage_verify import FileCheckKind
from .worker_jobs import check_leadership


class StorageOpsService:
    """What the storage-ops API does, kept apart from FastAPI for testing."""

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        registry: StorageRegistry,
        *,
        audit: AuditLog | None = None,
        clock=dt_now,
    ):
        self.mdb = mdb
        self.coll = mdb[OPS_COLLECTION]
        self.registry = registry
        self.audit = audit or registry.audit
        self.clock = clock

    async def create(
        self,
        data: StorageOpIn,
        actor: Any = None,
        *,
        trigger: str = "manual",
        scheduled_id: UUID | None = None,
    ) -> StorageOpOut:
        """Validate and queue a job."""
        source = await self.registry.get(data.source)
        if data.orgId and not await self.mdb["organizations"].find_one(
            {"_id": data.orgId}, {"_id": 1}
        ):
            raise StorageRegistryError("org_not_found", 404)

        target = kind = days = None
        if data.type == StorageOpType.MIGRATE:
            if not data.target:
                raise StorageRegistryError("storage_op_target_required")
            if data.target == data.source:
                raise StorageRegistryError("storage_op_same_storage")
            if source.role != StorageRole.POOL:
                raise StorageRegistryError("storage_op_replica_source")
            dest = await self.registry.get(data.target)
            if (
                dest.role != StorageRole.POOL
                or dest.status != StorageStatus.ACTIVE
                or dest.health == StorageHealth.FAILED
            ):
                raise StorageRegistryError("storage_target_not_writable")
            target = data.target
            days = data.deleteSourceAfterDays
            if days is None:
                days = (
                    await self.registry.settings.get_system()
                ).storage.deleteSourceAfterDays
        else:
            if data.target:
                raise StorageRegistryError("storage_op_target_not_allowed")
            if data.kind is None:
                raise StorageRegistryError("storage_op_kind_required")
            kind = data.kind

        now = self.clock()
        op = StorageOp(
            id=scheduled_id or uuid4(),
            type=data.type,
            source=data.source,
            target=target,
            orgId=data.orgId,
            kind=kind,
            deleteSourceAfterDays=days,
            state=StorageOpState.QUEUED,
            trigger=trigger,  # type: ignore[arg-type]
            created=now,
            createdBy=getattr(actor, "email", None),
            modified=now,
        )
        doc = op.to_doc()
        doc["activeKey"] = active_key(op.type, op.source, op.kind)
        check_leadership()
        try:
            await self.coll.insert_one(doc)
        except pymongo.errors.DuplicateKeyError as exc:
            raise StorageRegistryError("storage_op_conflict", 409) from exc
        await self.audit.record(
            "storage_op.create",
            str(op.id),
            actor=actor,
            details={
                "type": op.type.value,
                "source": op.source,
                "target": op.target,
                "kind": op.kind.value if op.kind else None,
                "orgId": str(op.orgId) if op.orgId else None,
                "trigger": trigger,
            },
        )
        return op.to_out()

    async def list(
        self,
        *,
        state: StorageOpState | None = None,
        storage_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[StorageOpOut], int]:
        """Jobs, newest first."""
        query: dict[str, Any] = {}
        if state:
            query["state"] = state.value
        if storage_id:
            query["$or"] = [{"source": storage_id}, {"target": storage_id}]
        total = await self.coll.count_documents(query)
        cursor = (
            self.coll.find(query)
            .sort([("created", -1), ("_id", 1)])
            .skip((page - 1) * page_size)
            .limit(page_size)
        )
        return [StorageOp.from_doc(doc).to_out() async for doc in cursor], total

    async def get_op(self, op_id: UUID) -> StorageOp:
        """Stored job or 404."""
        doc = await self.coll.find_one({"_id": op_id})
        if not doc:
            raise StorageRegistryError("storage_op_not_found", 404)
        return StorageOp.from_doc(doc)

    async def get(self, op_id: UUID) -> StorageOpOut:
        """API view of one job."""
        return (await self.get_op(op_id)).to_out()

    async def _transition(
        self,
        op_id: UUID,
        allowed: Iterable[StorageOpState],
        new_state: StorageOpState,
        action: str,
        actor: Any,
    ) -> StorageOpOut:
        now = self.clock()
        update: dict[str, Any] = {"$set": {"state": new_state.value, "modified": now}}
        if new_state == StorageOpState.CANCELED:
            update["$set"]["finished"] = now
            update["$unset"] = {"activeKey": ""}
        if new_state == StorageOpState.QUEUED:
            update["$set"]["blockedReason"] = None
        doc = await self.coll.find_one_and_update(
            {"_id": op_id, "state": {"$in": [s.value for s in allowed]}},
            update,
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            await self.get_op(op_id)  # 404 when it does not exist
            raise StorageRegistryError("storage_op_bad_state")
        await self.audit.record(action, str(op_id), actor=actor)
        return StorageOp.from_doc(doc).to_out()

    async def pause(self, op_id: UUID, actor: Any = None) -> StorageOpOut:
        """queued/running -> paused (takes effect after the current file)."""
        return await self._transition(
            op_id,
            (StorageOpState.QUEUED, StorageOpState.RUNNING),
            StorageOpState.PAUSED,
            "storage_op.pause",
            actor,
        )

    async def resume(self, op_id: UUID, actor: Any = None) -> StorageOpOut:
        """paused -> queued; the worker continues from the saved cursor."""
        return await self._transition(
            op_id,
            (StorageOpState.PAUSED,),
            StorageOpState.QUEUED,
            "storage_op.resume",
            actor,
        )

    async def cancel(self, op_id: UUID, actor: Any = None) -> StorageOpOut:
        """Any active state -> canceled. Files already moved stay moved."""
        return await self._transition(
            op_id,
            ACTIVE_OP_STATES,
            StorageOpState.CANCELED,
            "storage_op.cancel",
            actor,
        )

    async def schedule_quick_checks(
        self, *, fire: datetime | None = None
    ) -> builtins.list[UUID]:
        """Queue a quick check of every bucket that is not disabled or
        failed and has none active (``quickCheckCron``)."""
        await self.registry.refresh()
        created: builtins.list[UUID] = []
        for backend in sorted(self.registry.cached_backends(), key=lambda b: b.id):
            if (
                backend.status == StorageStatus.DISABLED
                or backend.health == StorageHealth.FAILED
            ):
                continue
            try:
                # Replaying a partially scheduled minute must not recreate
                # checks already finished by a previous worker.
                scheduled_id = None
                if fire is not None:
                    scheduled_id = uuid5(
                        NAMESPACE_URL,
                        f"sd:quick:{backend.id}:{fire.astimezone(UTC).isoformat()}",
                    )
                op = await self.create(
                    StorageOpIn(
                        type=StorageOpType.VERIFY,
                        source=backend.id,
                        kind=FileCheckKind.QUICK,
                    ),
                    trigger="schedule",
                    scheduled_id=scheduled_id,
                )
            except StorageRegistryError as exc:
                if exc.code != "storage_op_conflict":
                    raise
                continue
            created.append(op.id)
        return created
