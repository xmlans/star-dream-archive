"""Global crawl task queue backed by ``sd_crawl_tasks`` (design section 3)."""

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import pymongo
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

from ..utils import dt_now
from . import dedupe
from .audit import AuditLog

TASKS_COLLECTION = "sd_crawl_tasks"
MAX_HISTORY_ENTRIES = 50

TaskType = Literal["crawl", "qa"]
TaskState = Literal[
    "queued",
    "assigned",
    "running",
    "pausing",
    "paused",
    "stopping",
    "finishing",
    "done",
    "failed",
    "canceled",
]
TaskExecutor = Literal["k8s", "agent"]
WaitReason = Literal[
    "global_limit",
    "org_limit",
    "no_storage_capacity",
    "no_executor",
    "requirements_unmet",
    "dispatch_paused",
]

ACTIVE_TASK_STATES: tuple[TaskState, ...] = (
    "assigned",
    "running",
    "pausing",
    "paused",
    "stopping",
    "finishing",
)
TERMINAL_TASK_STATES: tuple[TaskState, ...] = ("done", "failed", "canceled")
WAITING_CRAWL_STATES = ("starting", "waiting_capacity", "waiting_org_limit")


class TaskQueueError(Exception):
    """Task queue rule violated. ``code`` is the HTTP error detail."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


class TaskRequirements(BaseModel):
    """Scheduling constraints for a crawl task."""

    browserWindows: int = Field(default=1, ge=0)
    needsProfile: bool = False
    dedupe: bool = False
    qa: bool = False
    proxy: bool = False
    regions: list[str] = Field(default_factory=list)
    nodeId: str | None = None


class TaskLease(BaseModel):
    """Agent execution lease."""

    id: UUID
    nodeId: str
    expiresAt: datetime
    ackDeadline: datetime
    storeFilename: str | None = None


class TaskDesired(BaseModel):
    """Pending control commands for agent-executed tasks."""

    pause: bool = False
    stop: bool = False
    cancel: bool = False


class TaskHistoryEntry(BaseModel):
    """One state transition entry (capped at MAX_HISTORY_ENTRIES)."""

    at: datetime
    state: str
    reason: str | None = None


class CrawlTaskDoc(BaseModel):
    """Stored task document in ``sd_crawl_tasks``."""

    id: UUID
    crawlId: str
    qaSourceCrawlId: str | None = None
    oid: UUID
    cid: UUID | None = None
    type: TaskType = "crawl"
    priority: int = 0
    state: TaskState = "queued"
    waitReason: WaitReason | None = None
    requirements: TaskRequirements = Field(default_factory=TaskRequirements)
    executor: TaskExecutor | None = None
    nodeId: str | None = None
    storageId: str | None = None
    lease: TaskLease | None = None
    attempt: int = 0
    maxAttempts: int = 3
    lastSeq: int = 0
    desired: TaskDesired = Field(default_factory=TaskDesired)
    pauseExpired: bool = False
    queuedAt: datetime
    assignedAt: datetime | None = None
    startedAt: datetime | None = None
    finishedAt: datetime | None = None
    lastProgressAt: datetime | None = None
    nextAttemptAt: datetime | None = None
    history: list[TaskHistoryEntry] = Field(default_factory=list)

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> "CrawlTaskDoc":
        """Build from MongoDB document."""
        data = dict(doc)
        data["id"] = data.pop("_id")
        return cls.model_validate(data)

    def to_doc(self) -> dict[str, Any]:
        """Serialize to MongoDB document."""
        data = self.model_dump()
        data["_id"] = data.pop("id")
        return data

    def to_out(
        self,
        *,
        org_name: str | None = None,
        workflow_name: str | None = None,
    ) -> "CrawlTaskOut":
        """Serialize to API output model."""
        return CrawlTaskOut(
            **self.model_dump(),
            orgName=org_name,
            workflowName=workflow_name,
        )


class CrawlTaskOut(CrawlTaskDoc):
    """API output model with optional display enrichment."""

    orgName: str | None = None
    workflowName: str | None = None


class TaskPage(BaseModel):
    """GET /api/sd/tasks."""

    items: list[CrawlTaskOut]
    total: int
    page: int
    pageSize: int


class TaskQueue:
    """Service managing ``sd_crawl_tasks``."""

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        audit: AuditLog | None = None,
        *,
        clock: Callable[[], datetime] = dt_now,
    ):
        self.mdb = mdb
        self.coll = mdb[TASKS_COLLECTION]
        self.audit = audit or AuditLog(mdb)
        self.clock = clock

    # pylint: disable=too-many-arguments
    async def enqueue(
        self,
        *,
        crawl_id: str,
        oid: UUID,
        cid: UUID | None = None,
        task_type: TaskType = "crawl",
        qa_source_crawl_id: str | None = None,
        priority: int = 0,
        requirements: TaskRequirements | None = None,
        max_attempts: int = 3,
    ) -> CrawlTaskDoc:
        """Idempotently enqueue a task keyed by ``crawlId``."""
        now = self.clock()
        req = requirements or TaskRequirements(qa=task_type == "qa")
        if task_type == "qa" and not req.qa:
            req = req.model_copy(update={"qa": True})

        task = CrawlTaskDoc(
            id=uuid4(),
            crawlId=crawl_id,
            qaSourceCrawlId=qa_source_crawl_id,
            oid=oid,
            cid=cid,
            type=task_type,
            priority=priority,
            state="queued",
            requirements=req,
            maxAttempts=max(max_attempts, 1),
            queuedAt=now,
            nextAttemptAt=now,
            history=[TaskHistoryEntry(at=now, state="queued", reason="enqueued")],
        )
        try:
            await self.coll.insert_one(task.to_doc())
            return task
        except pymongo.errors.DuplicateKeyError:
            existing = await self.get_by_crawl_id(crawl_id)
            if existing is None:
                raise
            return existing

    async def get_task(self, task_id: UUID) -> CrawlTaskDoc | None:
        """Fetch task by ``_id``."""
        doc = await self.coll.find_one({"_id": task_id})
        return CrawlTaskDoc.from_doc(doc) if doc else None

    async def get_by_crawl_id(self, crawl_id: str) -> CrawlTaskDoc | None:
        """Fetch task by ``crawlId``."""
        doc = await self.coll.find_one({"crawlId": crawl_id})
        return CrawlTaskDoc.from_doc(doc) if doc else None

    @staticmethod
    def _due_filter(now: datetime) -> dict[str, Any]:
        return {
            "state": "queued",
            "$or": [{"nextAttemptAt": None}, {"nextAttemptAt": {"$lte": now}}],
        }

    async def list_queued_due(
        self, now: datetime | None = None, limit: int = 200
    ) -> list[CrawlTaskDoc]:
        """Queued tasks whose ``nextAttemptAt`` is due, highest priority then FIFO."""
        current_now = now or self.clock()
        cursor = (
            self.coll.find(self._due_filter(current_now))
            .sort([("priority", -1), ("queuedAt", 1)])
            .limit(limit)
        )
        return [CrawlTaskDoc.from_doc(doc) async for doc in cursor]

    async def count_active(
        self, *, executor: TaskExecutor | None = None, oid: UUID | None = None
    ) -> int:
        """Count tasks currently holding execution slots."""
        query: dict[str, Any] = {"state": {"$in": list(ACTIVE_TASK_STATES)}}
        if executor is not None:
            query["executor"] = executor
        if oid is not None:
            query["oid"] = oid
        return await self.coll.count_documents(query)

    # pylint: disable=too-many-arguments
    async def claim_for_dispatch(
        self,
        task_id: UUID,
        *,
        executor: TaskExecutor,
        storage_id: str,
        node_id: str | None = None,
        lease: TaskLease | None = None,
        expected_attempt: int | None = None,
        now: datetime | None = None,
    ) -> CrawlTaskDoc | None:
        """Atomically claim a queued task for k8s (running) or agent (assigned)."""
        current_now = now or self.clock()
        next_state: TaskState = "running" if executor == "k8s" else "assigned"
        set_doc: dict[str, Any] = {
            "state": next_state,
            "executor": executor,
            "storageId": storage_id,
            "waitReason": None,
            "nodeId": node_id,
            "lease": lease.model_dump() if lease else None,
            "assignedAt": current_now,
            "startedAt": None,
            "lastProgressAt": None,
            "lastSeq": 0,
            "pauseExpired": False,
            "desired": TaskDesired().model_dump(),
        }
        if executor == "k8s":
            set_doc["startedAt"] = current_now

        entry = TaskHistoryEntry(
            at=current_now, state=next_state, reason=f"dispatched:{executor}"
        ).model_dump()
        # Selection may predate a competing claim and requeue. Enforce both
        # the retry deadline and the attempt observed by this scheduler.
        query = self._due_filter(current_now)
        query["_id"] = task_id
        if expected_attempt is not None:
            query["attempt"] = expected_attempt
        doc = await self.coll.find_one_and_update(
            query,
            {
                "$set": set_doc,
                "$inc": {"attempt": 1},
                "$push": {
                    "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
                },
            },
            return_document=pymongo.ReturnDocument.AFTER,
        )
        return CrawlTaskDoc.from_doc(doc) if doc else None

    async def claim_next_for_k8s(
        self,
        task_id: UUID,
        *,
        storage_id: str,
        expected_attempt: int | None = None,
        now: datetime | None = None,
    ) -> CrawlTaskDoc | None:
        """Atomically transition a queued task to running on the k8s executor."""
        return await self.claim_for_dispatch(
            task_id,
            executor="k8s",
            storage_id=storage_id,
            expected_attempt=expected_attempt,
            now=now,
        )

    async def release_unsubmitted(self, task: CrawlTaskDoc) -> None:
        """Undo this exact claim on cancellation before CrawlJob submission."""
        entry = TaskHistoryEntry(
            at=self.clock(), state="queued", reason="dispatch_interrupted"
        ).model_dump()
        await self.coll.update_one(
            {
                "_id": task.id,
                "state": "running",
                "executor": "k8s",
                "attempt": task.attempt,
            },
            {
                "$set": {
                    "state": "queued",
                    "executor": None,
                    "assignedAt": None,
                    "startedAt": None,
                    "storageId": None,
                },
                "$push": {
                    "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
                },
            },
        )

    async def _propagate_wait_state(
        self, task: CrawlTaskDoc, wait_reason: WaitReason | None
    ) -> None:
        if wait_reason is None:
            return
        crawl_state = (
            "waiting_org_limit" if wait_reason == "org_limit" else "waiting_capacity"
        )
        if task.type == "qa" and task.qaSourceCrawlId:
            await self.mdb["crawls"].update_one(
                {
                    "_id": task.qaSourceCrawlId,
                    "qa.id": task.crawlId,
                    "qa.state": {"$in": list(WAITING_CRAWL_STATES)},
                },
                {"$set": {"qa.state": crawl_state}},
            )
        else:
            await self.mdb["crawls"].update_one(
                {
                    "_id": task.crawlId,
                    "type": "crawl",
                    "state": {"$in": list(WAITING_CRAWL_STATES)},
                },
                {"$set": {"state": crawl_state}},
            )

    async def set_wait_reason(
        self,
        task_id: UUID,
        wait_reason: WaitReason | None,
        *,
        now: datetime | None = None,
    ) -> CrawlTaskDoc | None:
        """Update waitReason on a queued task and propagate waiting state to crawls."""
        current = await self.get_task(task_id)
        if current is None or current.state != "queued":
            return None

        update: dict[str, Any] = {"$set": {"waitReason": wait_reason}}
        if wait_reason != current.waitReason:
            current_now = now or self.clock()
            entry = TaskHistoryEntry(
                at=current_now, state="queued", reason=wait_reason
            ).model_dump()
            update["$push"] = {
                "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
            }

        doc = await self.coll.find_one_and_update(
            {"_id": task_id, "state": "queued"},
            update,
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            return None

        updated = CrawlTaskDoc.from_doc(doc)
        await self._propagate_wait_state(updated, wait_reason)
        return updated

    async def mark_task_terminal(
        self,
        crawl_id: str,
        state: Literal["done", "failed", "canceled"],
        *,
        reason: str | None = None,
        now: datetime | None = None,
        expected_attempt: int | None = None,
        expected_agent: CrawlTaskDoc | None = None,
    ) -> CrawlTaskDoc | None:
        """Mark task for ``crawl_id`` terminal if not already terminal."""
        current_now = now or self.clock()
        entry = TaskHistoryEntry(
            at=current_now, state=state, reason=reason
        ).model_dump()
        query: dict[str, Any] = {
            "crawlId": crawl_id,
            "state": {"$nin": list(TERMINAL_TASK_STATES)},
            "finish.id": None,
        }
        if expected_attempt is not None:
            query.update(attempt=expected_attempt, state="running", executor="k8s")
        if expected_agent is not None:
            if expected_agent.lease is None:
                return None
            query.update(
                {
                    "_id": expected_agent.id,
                    "state": expected_agent.state,
                    "executor": "agent",
                    "lease.id": expected_agent.lease.id,
                    "lease.expiresAt": {"$gt": current_now},
                    "lastSeq": expected_agent.lastSeq,
                    "attempt": expected_agent.attempt,
                    "desired.cancel": expected_agent.desired.cancel,
                }
            )
        doc = await self.coll.find_one_and_update(
            query,
            {
                "$set": {
                    "state": state,
                    "waitReason": None,
                    "lease": None,
                    "finishedAt": current_now,
                },
                "$push": {
                    "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
                },
            },
            return_document=pymongo.ReturnDocument.AFTER,
        )
        return CrawlTaskDoc.from_doc(doc) if doc else None

    async def update_priority(
        self, task_id: UUID, priority: int, *, actor: Any = None
    ) -> CrawlTaskDoc:
        """Update task priority and record audit entry."""
        doc = await self.coll.find_one_and_update(
            {"_id": task_id},
            {"$set": {"priority": priority}},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            raise TaskQueueError("task_not_found", 404)
        task = CrawlTaskDoc.from_doc(doc)
        await self.audit.record(
            "task.priority",
            str(task_id),
            actor=actor,
            details={"crawlId": task.crawlId, "priority": priority},
        )
        return task

    async def requeue_failed(self, task_id: UUID, *, actor: Any = None) -> CrawlTaskDoc:
        """Requeue a ``failed`` task immediately and record audit entry."""
        existing = await self.get_task(task_id)
        if existing is None:
            raise TaskQueueError("task_not_found", 404)
        if existing.state != "failed":
            raise TaskQueueError("task_bad_state", 400)

        now = self.clock()
        entry = TaskHistoryEntry(
            at=now, state="queued", reason="manual_requeue"
        ).model_dump()
        doc = await self.coll.find_one_and_update(
            {"_id": task_id, "state": "failed", "attempt": existing.attempt},
            {
                "$set": {
                    "state": "queued",
                    "waitReason": None,
                    "executor": None,
                    "nodeId": None,
                    "lease": None,
                    "finishedAt": None,
                    "nextAttemptAt": now,
                    "pauseExpired": False,
                    "desired": TaskDesired().model_dump(),
                },
                "$push": {
                    "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
                },
            },
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not doc:
            raise TaskQueueError("task_bad_state", 400)

        task = CrawlTaskDoc.from_doc(doc)
        if task.type == "qa" and task.qaSourceCrawlId:
            await self.mdb["crawls"].update_one(
                {"_id": task.qaSourceCrawlId, "qa.id": task.crawlId},
                {"$set": {"qa.state": "starting", "qa.finished": None}},
            )
        elif existing.executor == "agent":
            # A retry gets a fresh lease and must not inherit an expired pause.
            # Scope this reset to the failed crawl observed before the queue CAS.
            await self.mdb["crawls"].update_one(
                {
                    "_id": task.crawlId,
                    "type": "crawl",
                    "state": {"$in": ["failed", "failed_not_logged_in"]},
                    "finished": existing.finishedAt,
                    "sdTaskId": str(task.id),
                },
                {
                    "$set": {
                        "state": "starting",
                        "finished": None,
                        "pausedAt": None,
                        "shouldPause": False,
                        "stopping": False,
                    },
                    "$unset": {"sdFinishId": ""},
                },
            )
        else:
            await self.mdb["crawls"].update_one(
                {"_id": task.crawlId, "type": "crawl"},
                {"$set": {"state": "starting", "finished": None}},
            )

        await self.audit.record(
            "task.requeue",
            str(task_id),
            actor=actor,
            details={"crawlId": task.crawlId},
        )
        return task

    async def cancel_task(
        self,
        task_id: UUID,
        *,
        crawl_ops: Any = None,
        org_ops: Any = None,
        actor: Any = None,
    ) -> CrawlTaskDoc:
        """Cancel a queued or active task and record audit entry."""
        task = await self.get_task(task_id)
        if task is None:
            raise TaskQueueError("task_not_found", 404)
        if task.state in TERMINAL_TASK_STATES or task.state == "finishing":
            raise TaskQueueError("task_bad_state", 400)

        now = self.clock()
        if task.state == "queued":
            entry = TaskHistoryEntry(
                at=now, state="canceled", reason="canceled"
            ).model_dump()
            doc = await self.coll.find_one_and_update(
                {"_id": task_id, "state": "queued"},
                {
                    "$set": {
                        "state": "canceled",
                        "waitReason": None,
                        "lease": None,
                        "finishedAt": now,
                    },
                    "$push": {
                        "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
                    },
                },
                return_document=pymongo.ReturnDocument.AFTER,
            )
            if not doc:
                raise TaskQueueError("task_bad_state", 400)
            canceled = CrawlTaskDoc.from_doc(doc)
            if canceled.type == "qa" and canceled.qaSourceCrawlId:
                await self.mdb["crawls"].update_one(
                    {"_id": canceled.qaSourceCrawlId, "qa.id": canceled.crawlId},
                    {"$set": {"qa.state": "canceled", "qa.finished": now}},
                )
            else:
                await self.mdb["crawls"].update_one(
                    {"_id": canceled.crawlId, "type": "crawl"},
                    {"$set": {"state": "canceled", "finished": now}},
                )
                # An earlier attempt may have used the dedupe index
                await dedupe.abandon(self.mdb, canceled.crawlId)
        elif task.executor == "k8s" and crawl_ops is not None and org_ops is not None:
            org = await org_ops.get_org_by_id(task.oid)
            if task.type == "qa" and task.qaSourceCrawlId:
                await crawl_ops.stop_crawl_qa_run(
                    task.qaSourceCrawlId, org, graceful=False
                )
            else:
                await crawl_ops.shutdown_crawl(task.crawlId, org, graceful=False)
            canceled = (
                await self.mark_task_terminal(
                    task.crawlId, "canceled", reason="canceled", now=now
                )
                or await self.get_task(task_id)
                or task
            )
        else:
            entry = TaskHistoryEntry(
                at=now, state="stopping", reason="cancel_requested"
            ).model_dump()
            doc = await self.coll.find_one_and_update(
                {
                    "_id": task_id,
                    "state": task.state,
                    "attempt": task.attempt,
                    "lease.id": task.lease.id if task.lease else None,
                },
                {
                    "$set": {"state": "stopping", "desired.cancel": True},
                    "$push": {
                        "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
                    },
                },
                return_document=pymongo.ReturnDocument.AFTER,
            )
            if not doc:
                raise TaskQueueError("task_bad_state", 400)
            canceled = CrawlTaskDoc.from_doc(doc)

        await self.audit.record(
            "task.cancel",
            str(task_id),
            actor=actor,
            details={"crawlId": canceled.crawlId, "executor": canceled.executor},
        )
        return canceled

    async def enrich_tasks(self, tasks: list[CrawlTaskDoc]) -> list[CrawlTaskOut]:
        """Attach optional ``orgName`` and ``workflowName`` for display."""
        if not tasks:
            return []
        oids = list({t.oid for t in tasks})
        cids = list({t.cid for t in tasks if t.cid is not None})

        org_names: dict[UUID, str] = {}
        async for doc in self.mdb["organizations"].find(
            {"_id": {"$in": oids}}, {"name": 1}
        ):
            if doc.get("name") is not None:
                org_names[doc["_id"]] = str(doc["name"])

        workflow_names: dict[UUID, str] = {}
        if cids:
            async for doc in self.mdb["crawl_configs"].find(
                {"_id": {"$in": cids}}, {"name": 1}
            ):
                if doc.get("name") is not None:
                    workflow_names[doc["_id"]] = str(doc["name"])

        return [
            t.to_out(
                org_name=org_names.get(t.oid),
                workflow_name=workflow_names.get(t.cid) if t.cid else None,
            )
            for t in tasks
        ]

    # pylint: disable=too-many-arguments
    async def list_tasks(
        self,
        *,
        state: TaskState | None = None,
        executor: TaskExecutor | None = None,
        node_id: str | None = None,
        oid: UUID | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[CrawlTaskOut], int]:
        """Paginated query of ``sd_crawl_tasks``."""
        query: dict[str, Any] = {}
        if state:
            query["state"] = state
        if executor:
            query["executor"] = executor
        if node_id:
            query["nodeId"] = node_id
        if oid:
            query["oid"] = oid

        sort_spec = (
            [("priority", -1), ("queuedAt", 1)]
            if state == "queued"
            else [("queuedAt", -1)]
        )
        total = await self.coll.count_documents(query)
        skip = (page - 1) * page_size
        docs = (
            await self.coll.find(query)
            .sort(sort_spec)
            .skip(skip)
            .limit(page_size)
            .to_list(page_size)
        )
        tasks = [CrawlTaskDoc.from_doc(doc) for doc in docs]
        return await self.enrich_tasks(tasks), total
