"""Durable handoff from Agent reports to recoverable crawl finalization."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import structlog
import pymongo
from pydantic import BaseModel, Field

from ..models import (
    RUNNING_AND_WAITING_STATES,
    SUCCESSFUL_STATES,
    TYPE_NON_RUNNING_STATES,
    CrawlStats,
)
from . import crawl_lifecycle, dedupe
from .file_catalog import entries_of
from .locks import MongoLease
from .storage_cleanup import PendingDeletes
from .storage_registry import COLLECTION as STORAGE_COLLECTION
from .storage_registry import usage_delta
from .task_queue import MAX_HISTORY_ENTRIES, CrawlTaskDoc, TaskHistoryEntry, TaskQueue
from .upload_sessions import PRESIGN_TTL_SECONDS
from .worker_jobs import WorkerContext, check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


class Finish(BaseModel):
    """Private payload on the task, excluded from public task responses."""

    id: UUID = Field(default_factory=uuid4)
    leaseId: UUID
    state: TYPE_NON_RUNNING_STATES
    at: datetime
    stats: CrawlStats | None = None
    profileUpdate: str | None = None
    applied: bool = False

    @property
    def terminal(self) -> Literal["done", "canceled", "failed"]:
        if self.state == "canceled":
            return "canceled"
        return "done" if self.state in SUCCESSFUL_STATES else "failed"


@dataclass
class AgentFinalizer:
    """A task stays in finishing until its effects and accounting have completed."""

    queue: TaskQueue
    crawls: Any = None
    orgs: Any = None
    workflows: Any = None
    pages: Any = None
    collections: Any = None
    webhooks: Any = None

    async def stage(
        self,
        task: CrawlTaskDoc,
        finish: Finish,
        *,
        seq: int | None = None,
        reason: str | None = None,
    ) -> bool:
        """Accept a report or a sweep decision in a single conditional write."""
        if (
            task.lease is None
            or task.lease.id != finish.leaseId
            or task.type != "crawl"
        ):
            return False
        check_leadership()
        query: dict[str, Any] = {
            "_id": task.id,
            "executor": "agent",
            "nodeId": task.nodeId,
            "state": task.state,
            "lease.id": finish.leaseId,
            "attempt": task.attempt,
            "lastSeq": task.lastSeq,
            "desired.cancel": task.desired.cancel,
            "desired.stop": task.desired.stop,
        }
        if seq is None:
            # An online heartbeat may have renewed since the sweep read this task.
            query["lease.expiresAt"] = task.lease.expiresAt
        else:
            if seq <= task.lastSeq or task.startedAt is None:
                return False
            query["lease.expiresAt"] = {"$gt": finish.at}
        entry = TaskHistoryEntry(
            at=finish.at, state="finishing", reason=reason or finish.state
        )
        result = await self.queue.coll.update_one(
            query,
            {
                "$set": {
                    "state": "finishing",
                    "lease": None,
                    "lastSeq": seq or task.lastSeq,
                    "finish": finish.model_dump(),
                },
                "$push": {
                    "history": {
                        "$each": [entry.model_dump()],
                        "$slice": -MAX_HISTORY_ENTRIES,
                    }
                },
            },
        )
        return bool(result.matched_count)

    async def _counters(
        self, task: CrawlTaskDoc, finish: Finish, *, reserve: bool
    ) -> None:
        # A delayed $inc can only consume a reservation once. After cleanup
        # the reservation no longer exists, so old writes cannot match.
        root = f"sdAgentFinish.{finish.id.hex}"
        targets = [("organizations", task.oid)]
        if task.cid is not None:
            targets.append(("crawl_configs", task.cid))
        for name, key in targets:
            check_leadership()
            coll = self.queue.mdb[name]
            if reserve:
                await coll.update_one(
                    {"_id": key, root: {"$exists": False}},
                    {
                        "$set": {
                            root: {"usage": False, "workflow": False, "bytes": False}
                        }
                    },
                )
            else:
                await coll.update_one({"_id": key}, {"$unset": {root: ""}})
        if not reserve and finish.terminal != "done":
            check_leadership()
            await self.queue.mdb[STORAGE_COLLECTION].update_many(
                {root: {"$exists": True}}, {"$unset": {root: ""}}
            )
            await self.queue.mdb["crawls"].update_one(
                {"_id": task.crawlId, "sdFinishId": finish.id},
                {"$unset": {"sdFailedFiles": ""}},
            )

    async def _failed_files(
        self, task: CrawlTaskDoc, finish: Finish, crawl: dict
    ) -> None:
        """Detach files atomically with the crawl result and drain the saved list.

        Direct S3 deletes before clearing the crawl would count the same files
        again after a crash. The existing worker checks references before deletion.
        """
        files = crawl.get("sdFailedFiles") or []
        if not files:
            return
        entries = entries_of(
            "crawls", {"_id": task.crawlId, "oid": task.oid, "files": files}
        )
        if len(entries) != len(files) or any(
            not file.filename.startswith(f"{task.oid}/") for file in entries
        ):
            raise RuntimeError("unexpected Agent file reference")
        pending = PendingDeletes(self.queue.mdb)
        totals: dict[str, tuple[int, int]] = {}
        for file in entries:
            size, count = totals.get(file.storage_name, (0, 0))
            totals[file.storage_name] = (size + file.size, count + 1)
            await pending.schedule(
                file.storage_name,
                file.filename,
                ref=file.ref,
                not_before=finish.at + timedelta(seconds=PRESIGN_TTL_SECONDS),
                reason="agent_failed",
                size=file.size,
                op_id=finish.id,
                preserve_later=True,
            )
        marker = f"sdAgentFinish.{finish.id.hex}.bytes"
        for name, (size, count) in totals.items():
            check_leadership()
            await self.queue.mdb[STORAGE_COLLECTION].update_one(
                {"_id": name, marker: False},
                [{"$set": {marker: True, **usage_delta(-size, -count)}}],
            )
        size = sum(entry.size for entry in entries)
        check_leadership()
        await self.queue.mdb["organizations"].update_one(
            {"_id": task.oid, marker: False},
            {
                "$set": {marker: True},
                "$inc": {
                    "bytesStored": -size,
                    "bytesStoredCrawls": -size,
                    "bytesStoredActiveCrawls": -size,
                },
            },
        )

    async def _apply(
        self, task: CrawlTaskDoc, finish: Finish, lease: MongoLease
    ) -> bool:
        query = {
            "_id": task.id,
            "state": "finishing",
            "finish.id": finish.id,
            "finish.applied": False,
        }
        crawls = self.queue.mdb["crawls"]
        updates: dict[str, Any] = {
            "state": finish.state,
            "finished": finish.at,
            "sdFinishId": finish.id,
        }
        if finish.stats is not None:
            updates["stats"] = finish.stats.model_dump()
        write: dict[str, Any] = {"$set": updates}
        if finish.terminal != "done":
            updates.update(fileCount=0, fileSize=0)
            write["$rename"] = {"files": "sdFailedFiles"}
        check_leadership()
        crawl = await crawls.find_one_and_update(
            {
                "_id": task.crawlId,
                "type": "crawl",
                "state": {"$in": list(RUNNING_AND_WAITING_STATES)},
                "sdLeaseId": {"$in": [None, finish.leaseId]},
                "oid": {"$in": [None, task.oid]},
                "deleting": None,
                "deleted": {"$ne": True},
            },
            write,
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if not crawl:
            crawl = await crawls.find_one({"_id": task.crawlId})
        if crawl and not crawl.get("deleting") and not crawl.get("deleted"):
            if (
                crawl.get("sdFinishId") != finish.id
                or crawl.get("state") != finish.state
            ):
                raise RuntimeError("crawl no longer belongs to this completion")
            await self._counters(task, finish, reserve=True)
            if finish.terminal != "done":
                marker = f"sdAgentFinish.{finish.id.hex}.bytes"
                storage_names = {
                    file["storage"]["name"] for file in crawl.get("sdFailedFiles") or []
                }
                if storage_names:
                    await self.queue.mdb[STORAGE_COLLECTION].update_many(
                        {
                            "_id": {"$in": list(storage_names)},
                            marker: {"$exists": False},
                        },
                        {"$set": {marker: False}},
                    )
            if not await lease.acquire() or not await self.queue.coll.find_one(
                query, {"_id": 1}
            ):
                return False
            check_leadership()
            if finish.terminal != "done":
                await self._failed_files(task, finish, crawl)
            if self.orgs is not None and finish.state in SUCCESSFUL_STATES:
                await crawl_lifecycle.inc_crawl_complete_stats(
                    self.orgs,
                    crawl_id=task.crawlId,
                    oid=task.oid,
                    started=crawl.get("started") or task.startedAt,
                    finished=finish.at,
                    completion_id=finish.id,
                )
            if task.cid is not None and self.crawls is not None:
                if any(
                    dep is None
                    for dep in (
                        self.workflows,
                        self.pages,
                        self.orgs,
                        self.collections,
                        self.webhooks,
                    )
                ):
                    raise RuntimeError("incomplete Agent finalization dependencies")
                check_leadership()
                await crawl_lifecycle.do_crawl_finished_tasks(
                    self.crawls,
                    self.workflows,
                    self.pages,
                    self.orgs,
                    self.collections,
                    self.webhooks,
                    crawl_id=task.crawlId,
                    db_crawl_id=task.crawlId,
                    cid=task.cid,
                    oid=task.oid,
                    state=finish.state,
                    files_added_size=int(crawl.get("fileSize") or 0),
                    profileid=crawl.get("profileid"),
                    profile_update=finish.profileUpdate,
                    # Dependencies are recorded by the lookup, not by the node.
                    req_crawls=None,
                    completion_id=finish.id,
                )
            # After the crawl has joined its collections, which decide what the
            # index contains.
            check_leadership()
            await dedupe.finish_crawl(
                self.queue.mdb, crawl, success=finish.terminal == "done"
            )
        check_leadership()
        if not await lease.acquire():
            return False
        changed = await self.queue.coll.update_one(
            query, {"$set": {"finish.applied": True}}
        )
        return bool(changed.matched_count)

    async def resume(self, task_id: UUID, finish_id: UUID) -> bool:
        """Replay from Mongo only. Each invocation uses a fresh lease handle."""
        check_leadership()
        lease = MongoLease(
            self.queue.mdb, f"sd-finish:{task_id}", uuid4().hex, ttl_seconds=120
        )
        if not await lease.acquire():
            return False
        try:
            query = {"_id": task_id, "state": "finishing", "finish.id": finish_id}
            raw = await self.queue.coll.find_one(query)
            if not raw:
                return False
            task = CrawlTaskDoc.from_doc(raw)
            finish = Finish.model_validate(raw["finish"])
            if not finish.applied and not await self._apply(task, finish, lease):
                return False
            await self._counters(task, finish, reserve=False)
            check_leadership()
            entry = TaskHistoryEntry(
                at=finish.at, state=finish.terminal, reason=finish.state
            )
            changed = await self.queue.coll.update_one(
                {**query, "finish.applied": True},
                {
                    "$set": {
                        "state": finish.terminal,
                        "finishedAt": finish.at,
                        "waitReason": None,
                    },
                    "$unset": {"finish": ""},
                    "$push": {
                        "history": {
                            "$each": [entry.model_dump()],
                            "$slice": -MAX_HISTORY_ENTRIES,
                        }
                    },
                },
            )
            return bool(changed.matched_count)
        finally:
            await lease.release()


async def recover_agent_finishes(ctx: WorkerContext) -> None:
    """Recover interrupted API and worker finalizations independently of dispatch."""
    queue = TaskQueue(ctx.mdb)
    finalizer = AgentFinalizer(
        queue,
        ctx.crawl_ops,
        ctx.org_ops,
        ctx.crawl_ops.crawl_configs,
        ctx.page_ops,
        ctx.coll_ops,
        ctx.crawl_ops.event_webhook_ops,
    )
    cursor = queue.coll.find(
        {"state": "finishing", "executor": "agent", "finish.id": {"$exists": True}},
        {"_id": 1, "finish.id": 1},
    )
    async for doc in cursor:
        check_leadership()
        try:
            await finalizer.resume(doc["_id"], doc["finish"]["id"])
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("sd_agent_finish_recovery_failed", task_id=str(doc["_id"]))
