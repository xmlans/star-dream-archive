"""External node agent executor for ``sd_crawl_tasks`` (design 3.3-3.6)."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from ...models import RUNNING_AND_WAITING_STATES, StorageRef
from ...utils import dt_now
from ..agent_finish import AgentFinalizer, Finish
from ..nodes import NodeDoc, NodesStore, is_node_online
from ..settings import (
    CrawlerResourceSettings,
    SchedulerSettings,
    SettingsStore,
    SystemSettings,
)
from ..task_queue import (
    ACTIVE_TASK_STATES,
    MAX_HISTORY_ENTRIES,
    CrawlTaskDoc,
    TaskDesired,
    TaskHistoryEntry,
    TaskLease,
    TaskQueue,
)
from ..worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

DEFAULT_ACK_DEADLINE_SECONDS = 30


def agent_filename(template: str, attempt: int) -> str:
    """Disambiguate retries and the segments uploaded at each pause."""
    stem = template.removesuffix(".wacz")
    if "@ts" not in stem:
        stem += "-@ts"
    return f"{stem}-a{attempt}.wacz"


def _sched_settings(settings: Any) -> SchedulerSettings:
    if isinstance(settings, SystemSettings):
        return SchedulerSettings.model_validate(settings.scheduler.model_dump())
    if isinstance(settings, SchedulerSettings):
        return settings
    if settings is None:
        return SchedulerSettings()
    sched = getattr(settings, "scheduler", None)
    if sched is not None:
        return SchedulerSettings.model_validate(sched.model_dump())
    return SchedulerSettings(
        leaseSeconds=int(getattr(settings, "leaseSeconds", 60)),
        heartbeatSeconds=int(getattr(settings, "heartbeatSeconds", 15)),
        offlineAfterSeconds=int(getattr(settings, "offlineAfterSeconds", 45)),
        offlineGraceSeconds=int(getattr(settings, "offlineGraceSeconds", 300)),
        pausedOfflineGraceSeconds=int(
            getattr(settings, "pausedOfflineGraceSeconds", 86400)
        ),
        maxAttempts=int(getattr(settings, "maxAttempts", 3)),
        retryBackoffSeconds=int(getattr(settings, "retryBackoffSeconds", 60)),
    )


def _crawler_resources(
    settings: Any, crawler_resources: CrawlerResourceSettings | None
) -> CrawlerResourceSettings:
    if crawler_resources is not None:
        return crawler_resources
    if isinstance(settings, SystemSettings):
        return CrawlerResourceSettings.model_validate(
            settings.crawlerResources.model_dump()
        )
    res = getattr(settings, "crawlerResources", None)
    if res is not None:
        return CrawlerResourceSettings.model_validate(res.model_dump())
    return CrawlerResourceSettings()


def score_node(node: NodeDoc, *, slots_used: int) -> float:
    """Compute node score: 0.5*free_slot_ratio + 0.3*free_mem_ratio + 0.2*(1 - load1/cpuCount)."""
    slots_total = max(node.slotsTotal, 1)
    free_slot_ratio = max(0.0, (slots_total - slots_used) / slots_total)

    reported = node.reported
    if reported is None:
        return 0.0

    if reported.memTotal > 0:
        free_mem_ratio = max(0.0, min(reported.memAvailable / reported.memTotal, 1.0))
    else:
        free_mem_ratio = 0.0

    cpu_count = max(reported.cpuCount, 1)
    cpu_free_ratio = max(0.0, min(1.0 - (reported.load1 / cpu_count), 1.0))

    return 0.5 * free_slot_ratio + 0.3 * free_mem_ratio + 0.2 * cpu_free_ratio


def _is_better_candidate(
    candidate: tuple[float, float, str],
    best: tuple[float, float, str] | None,
) -> bool:
    if best is None:
        return True
    if candidate[0] != best[0]:
        return candidate[0] > best[0]
    if candidate[1] != best[1]:
        return candidate[1] > best[1]
    return candidate[2] < best[2]


# pylint: disable=too-many-arguments
def _node_eligible(
    task: CrawlTaskDoc,
    node: NodeDoc,
    *,
    offline_after_seconds: int,
    required_mem: int,
    min_free_disk: int,
    now: datetime,
    active_slots_by_node: Mapping[str, int] | None,
) -> int | None:
    """Return ``slots_used`` if ``node`` can run ``task``, else None."""
    if not node.enabled or node.revokedAt is not None or node.reported is None:
        return None
    if not is_node_online(node, now, offline_after_seconds):
        return None
    req = task.requirements
    region_mismatch = (
        (node.id != req.nodeId)
        if req.nodeId
        else (bool(req.regions) and node.labels.region not in req.regions)
    )
    if region_mismatch:
        return None
    db_used = active_slots_by_node.get(node.id, 0) if active_slots_by_node else 0
    slots_used = max(node.reported.slotsUsed, db_used)
    if (
        slots_used >= node.slotsTotal
        or node.reported.memAvailable < required_mem
        or node.reported.diskFree < min_free_disk
    ):
        return None
    return slots_used


# pylint: disable=too-many-arguments,too-many-locals
def select_best_node(
    task: CrawlTaskDoc,
    nodes: Sequence[NodeDoc],
    *,
    offline_after_seconds: int,
    mem_per_browser: int,
    min_free_disk: int,
    now: datetime,
    active_slots_by_node: Mapping[str, int] | None = None,
) -> NodeDoc | None:
    """Filter eligible nodes and pick the highest-scoring one (tie-break newest lastSeen)."""
    req = task.requirements
    if req.qa or req.proxy or task.type == "qa":
        return None

    required_mem = max(req.browserWindows, 0) * mem_per_browser
    best_key: tuple[float, float, str] | None = None
    best_node: NodeDoc | None = None

    for node in nodes:
        slots_used = _node_eligible(
            task,
            node,
            offline_after_seconds=offline_after_seconds,
            required_mem=required_mem,
            min_free_disk=min_free_disk,
            now=now,
            active_slots_by_node=active_slots_by_node,
        )
        if slots_used is None:
            continue
        sc = score_node(node, slots_used=slots_used)
        last_seen_ts = node.lastSeen.timestamp() if node.lastSeen else 0.0
        candidate_key = (sc, last_seen_ts, node.id)
        if _is_better_candidate(candidate_key, best_key):
            best_key = candidate_key
            best_node = node

    return best_node


class AgentExecutor:
    """Dispatches crawl tasks to external Docker nodes and sweeps expired leases."""

    # pylint: disable=too-many-arguments,too-many-instance-attributes
    def __init__(
        self,
        mdb: AsyncIOMotorDatabase | None = None,
        task_queue: TaskQueue | None = None,
        nodes_store: NodesStore | None = None,
        settings_store: SettingsStore | None = None,
        *,
        storage_ops: Any = None,
        org_ops: Any = None,
        crawl_ops: Any = None,
        crawl_config_ops: Any = None,
        page_ops: Any = None,
        coll_ops: Any = None,
        event_webhook_ops: Any = None,
        file_ops: Any = None,
        profile_ops: Any = None,
        clock: Callable[[], datetime] = dt_now,
    ):
        self.mdb = mdb
        self.task_queue = task_queue or (TaskQueue(mdb) if mdb is not None else None)
        self.nodes_store = nodes_store or (NodesStore(mdb) if mdb is not None else None)
        self.settings_store = settings_store or (
            SettingsStore(mdb) if mdb is not None else None
        )
        self.storage_ops = storage_ops
        self.org_ops = org_ops
        self.crawl_ops = crawl_ops
        self.crawl_config_ops = crawl_config_ops
        self.page_ops = page_ops
        self.coll_ops = coll_ops
        self.event_webhook_ops = event_webhook_ops
        self.file_ops = file_ops
        self.profile_ops = profile_ops
        self.clock = clock

    async def _active_slots_by_node(self) -> dict[str, int]:
        if self.task_queue is None:
            return {}
        counts: dict[str, int] = {}
        pipeline: list[dict[str, Any]] = [
            {
                "$match": {
                    "executor": "agent",
                    "nodeId": {"$ne": None},
                    "state": {"$in": list(ACTIVE_TASK_STATES)},
                }
            },
            {"$group": {"_id": "$nodeId", "count": {"$sum": 1}}},
        ]
        async for row in self.task_queue.coll.aggregate(pipeline):
            if row.get("_id"):
                counts[str(row["_id"])] = int(row["count"])
        return counts

    # pylint: disable=too-many-arguments
    async def select_node(
        self,
        task: CrawlTaskDoc,
        nodes_or_settings: Sequence[NodeDoc] | Any = None,
        *,
        nodes: Sequence[NodeDoc] | None = None,
        settings: Any = None,
        crawler_resources: CrawlerResourceSettings | None = None,
        now: datetime | None = None,
    ) -> NodeDoc | None:
        """Select the best eligible node for ``task``.

        Accepts either ``select_node(task, nodes, settings=..., now=...)`` or
        ``select_node(task, settings)`` (used by ``Scheduler.tick``).
        """
        current_now = now or self.clock()
        if isinstance(nodes_or_settings, (list, tuple)):
            candidate_nodes = list(nodes_or_settings)
            eff_settings = settings
        else:
            eff_settings = settings if settings is not None else nodes_or_settings
            if nodes is not None:
                candidate_nodes = list(nodes)
            elif self.nodes_store is not None:
                candidate_nodes = await self.nodes_store.list_all_docs()
            else:
                candidate_nodes = []

        sched = _sched_settings(eff_settings)
        res = _crawler_resources(eff_settings, crawler_resources)
        if (
            crawler_resources is None
            and not isinstance(eff_settings, SystemSettings)
            and getattr(eff_settings, "crawlerResources", None) is None
            and self.settings_store is not None
        ):
            system = await self.settings_store.get_system()
            res = CrawlerResourceSettings.model_validate(
                system.crawlerResources.model_dump()
            )

        active_slots = await self._active_slots_by_node()
        return select_best_node(
            task,
            candidate_nodes,
            offline_after_seconds=sched.offlineAfterSeconds,
            mem_per_browser=res.agentMemPerBrowser,
            min_free_disk=res.minFreeDisk,
            now=current_now,
            active_slots_by_node=active_slots,
        )

    # pylint: disable=too-many-arguments
    async def dispatch(
        self,
        task: CrawlTaskDoc,
        node: NodeDoc,
        storage_id: str,
        *,
        settings: Any = None,
        lease_seconds: int | None = None,
        ack_deadline_seconds: int = DEFAULT_ACK_DEADLINE_SECONDS,
        now: datetime | None = None,
    ) -> CrawlTaskDoc | None:
        """Atomically claim ``task`` for ``node`` with a new execution lease."""
        if self.task_queue is None:
            raise RuntimeError("AgentExecutor requires a TaskQueue")
        current_now = now or self.clock()
        sched = _sched_settings(settings)
        eff_lease = lease_seconds if lease_seconds is not None else sched.leaseSeconds
        lease = TaskLease(
            id=uuid4(),
            nodeId=node.id,
            expiresAt=current_now + timedelta(seconds=eff_lease),
            ackDeadline=current_now + timedelta(seconds=ack_deadline_seconds),
        )
        check_leadership()
        claimed = await self.task_queue.claim_for_dispatch(
            task.id,
            executor="agent",
            storage_id=storage_id,
            node_id=node.id,
            lease=lease,
            expected_attempt=task.attempt,
            now=current_now,
        )
        if claimed is None:
            return None

        if self.storage_ops is not None:
            check_leadership()
            await self.storage_ops.record_crawl_storage(
                task.crawlId, StorageRef(name=storage_id)
            )
        if self.mdb is not None:
            check_leadership()
            await self.mdb["crawls"].update_one(
                {"_id": task.crawlId},
                {
                    "$set": {
                        "sdTaskId": str(task.id),
                        "sdExecutor": "agent",
                        "sdNodeId": node.id,
                        "sdLeaseId": lease.id,
                    }
                },
            )
        return claimed

    async def _resolve_profile_key(
        self, crawlconfig: Any, org: Any, profile_key: str | None
    ) -> str | None:
        if profile_key is not None:
            return profile_key
        if not getattr(crawlconfig, "profileid", None) or org is None:
            return None
        prof_ops = self.profile_ops or getattr(self.crawl_config_ops, "profiles", None)
        if prof_ops is None:
            return None
        profile = await prof_ops.get_profile(crawlconfig.profileid, org)
        return profile.resource.filename if profile and profile.resource else None

    async def _resolve_userid(
        self, task: CrawlTaskDoc, crawlconfig: Any, userid: str | None
    ) -> str:
        if userid:
            return userid
        if self.mdb is not None:
            crawl_doc = await self.mdb["crawls"].find_one(
                {"_id": task.crawlId}, {"userid": 1}
            )
            if crawl_doc and crawl_doc.get("userid"):
                return str(crawl_doc["userid"])
        if crawlconfig is not None:
            return str(
                getattr(crawlconfig, "lastStartedBy", None)
                or getattr(crawlconfig, "modifiedBy", None)
                or getattr(crawlconfig, "createdBy", None)
                or ""
            )
        return ""

    # pylint: disable=too-many-arguments,too-many-locals
    async def build_task_spec(
        self,
        task: CrawlTaskDoc,
        *,
        crawlconfig: Any = None,
        org: Any = None,
        crawler_resources: CrawlerResourceSettings | None = None,
        profile_key: str | None = None,
        userid: str | None = None,
        seed_file_url: str | None = None,
    ) -> dict[str, Any]:
        """Build the ``TaskSpec`` payload delivered to the node agent."""
        if org is None and self.org_ops is not None:
            org = await self.org_ops.get_org_by_id(task.oid)
        if crawlconfig is None and self.crawl_config_ops is not None and task.cid:
            crawlconfig = await self.crawl_config_ops.get_crawl_config(
                task.cid, task.oid
            )

        if crawler_resources is None:
            if self.settings_store is not None:
                system = await self.settings_store.get_system()
                crawler_resources = CrawlerResourceSettings.model_validate(
                    system.crawlerResources.model_dump()
                )
            else:
                crawler_resources = CrawlerResourceSettings()

        if crawlconfig is not None and self.crawl_config_ops is not None:
            if org is not None:
                self.crawl_config_ops.ensure_quota_page_limit(crawlconfig, org)
            self.crawl_config_ops.ensure_timeout_defaults(crawlconfig)

        raw_config: dict[str, Any] = (
            dict(crawlconfig.get_raw_config())
            if crawlconfig is not None and hasattr(crawlconfig, "get_raw_config")
            else {}
        )
        seed_file_id = raw_config.pop("seedFileId", None)
        if seed_file_url:
            raw_config["seedFile"] = seed_file_url
        elif seed_file_id and self.file_ops is not None and org is not None:
            seed_out, _ = await self.file_ops.get_seed_file_out(
                seed_file_id, org, force_update_presigned=True
            )
            raw_config["seedFile"] = seed_out.path

        channel = getattr(crawlconfig, "crawlerChannel", None) or "default"
        crawler_image = (
            self.crawl_config_ops.get_channel_crawler_image(channel)
            if self.crawl_config_ops is not None
            else None
        ) or "docker.io/webrecorder/browsertrix-crawler:latest"
        if crawler_image.startswith("webrecorder/"):
            crawler_image = "docker.io/" + crawler_image

        eff_profile_key = await self._resolve_profile_key(crawlconfig, org, profile_key)
        workers = int(
            getattr(crawlconfig, "browserWindows", None)
            or task.requirements.browserWindows
            or crawler_resources.defaultBrowserWindows
        )

        store_filename = (
            task.lease.storeFilename if task.lease else None
        ) or agent_filename(
            getattr(crawlconfig, "crawlFilenameTemplate", None)
            or getattr(self.crawl_config_ops, "default_filename_template", None)
            or "@ts-@hostsuffix.wacz",
            task.attempt,
        )
        warc_prefix = (
            self.crawl_config_ops.get_warc_prefix(org, crawlconfig)
            if self.crawl_config_ops is not None
            and org is not None
            and crawlconfig is not None
            else str(task.oid)
        )
        store_path = (
            StorageRef(name=task.storageId).get_storage_extra_path(str(task.oid))
            if task.storageId
            else f"{task.oid}/"
        )
        eff_userid = await self._resolve_userid(task, crawlconfig, userid)
        return {
            "taskId": str(task.id),
            "leaseId": str(task.lease.id) if task.lease else "",
            "crawlId": task.crawlId,
            "crawlerImage": crawler_image,
            "crawlConfig": raw_config,
            "args": {
                "workers": workers,
                "sizeLimit": int(getattr(crawlconfig, "maxCrawlSize", 0) or 0),
                "timeLimit": int(getattr(crawlconfig, "crawlTimeout", 0) or 0),
                "maxPageLimit": int(raw_config.get("limit") or 0),
                "saveProfile": False,
                "generateWACZ": True,
                "writePagesToRedis": True,
                "logErrorsToRedis": True,
                # Collection covers are picked from these. Full-size screenshots
                # ("view") only serve QA, which needs Kubernetes.
                "screenshot": "thumbnail",
                "text": "to-warc",
            },
            "env": {
                "CRAWL_ID": task.crawlId,
                "STORE_PATH": store_path,
                "STORE_FILENAME": store_filename,
                "WARC_PREFIX": warc_prefix,
                "STORE_USER": eff_userid,
            },
            "profileKey": eff_profile_key,
            "dedupe": task.requirements.dedupe,
            "limits": {
                "cpu": float(workers * crawler_resources.agentCpuPerBrowser),
                "memory": int(workers * crawler_resources.agentMemPerBrowser),
            },
        }

    async def _requeue_from_assigned(
        self, task_queue: TaskQueue, task: CrawlTaskDoc, now: datetime
    ) -> bool:
        if task.lease is None:
            return False
        entry = TaskHistoryEntry(
            at=now, state="queued", reason="ack_timeout"
        ).model_dump()
        update: dict[str, Any] = {
            "$set": {
                "state": "queued",
                "waitReason": None,
                "executor": None,
                "nodeId": None,
                "lease": None,
                "nextAttemptAt": now,
                "desired": TaskDesired().model_dump(),
            },
            "$push": {"history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}},
        }
        if task.attempt > 0:
            update["$inc"] = {"attempt": -1}
        doc = await task_queue.coll.find_one_and_update(
            {"_id": task.id, "state": "assigned", "lease.id": task.lease.id},
            update,
        )
        if doc is None:
            return False
        await task_queue.mdb["crawls"].update_one(
            {"_id": task.crawlId, "sdLeaseId": task.lease.id},
            {"$unset": {"sdExecutor": "", "sdNodeId": "", "sdLeaseId": ""}},
        )
        return True

    @staticmethod
    async def requeue_task_with_backoff(
        task_queue: TaskQueue,
        task: CrawlTaskDoc,
        *,
        retry_backoff_seconds: int,
        reason: str,
        now: datetime,
        extra_filter: Mapping[str, Any] | None = None,
    ) -> bool:
        """Return ``task`` to ``queued`` with exponential backoff and reset crawl state."""
        backoff = retry_backoff_seconds * (2 ** max(task.attempt - 1, 0))
        next_attempt = now + timedelta(seconds=backoff)
        entry = TaskHistoryEntry(at=now, state="queued", reason=reason).model_dump()
        if task.lease is None:
            return False
        query: dict[str, Any] = {
            "_id": task.id,
            "state": task.state,
            "attempt": task.attempt,
            "lease.id": task.lease.id,
            "lastSeq": task.lastSeq,
        }
        if extra_filter:
            query["$and"] = [extra_filter]
        doc = await task_queue.coll.find_one_and_update(
            query,
            {
                "$set": {
                    "state": "queued",
                    "waitReason": None,
                    "executor": None,
                    "nodeId": None,
                    "lease": None,
                    "nextAttemptAt": next_attempt,
                    "desired": TaskDesired().model_dump(),
                },
                "$push": {
                    "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
                },
            },
        )
        if doc is None:
            return False
        await task_queue.mdb["crawls"].update_one(
            {
                "_id": task.crawlId,
                "type": "crawl",
                "sdLeaseId": task.lease.id,
                "state": {"$in": list(RUNNING_AND_WAITING_STATES)},
            },
            {
                "$set": {"state": "starting"},
                "$unset": {"sdExecutor": "", "sdNodeId": "", "sdLeaseId": ""},
            },
        )
        return True

    # pylint: disable=too-many-arguments
    async def _revoke_and_retry_or_fail(
        self,
        task_queue: TaskQueue,
        task: CrawlTaskDoc,
        *,
        sched: SchedulerSettings,
        reason: str,
        now: datetime,
        on_final_fail: Callable[[CrawlTaskDoc, str], Awaitable[None]] | None,
    ) -> bool:
        max_attempts = task.maxAttempts if task.maxAttempts != 3 else sched.maxAttempts
        lease_filter: dict[str, Any] = (
            {
                "lease.id": task.lease.id,
                "lease.expiresAt": task.lease.expiresAt,
                "lastSeq": task.lastSeq,
            }
            if task.lease is not None
            else {"lease": None}
        )

        lease_filter["desired.cancel"] = task.desired.cancel
        lease_filter["desired.stop"] = task.desired.stop
        if task.attempt < max_attempts and not (
            task.desired.stop or task.desired.cancel
        ):
            return await self.requeue_task_with_backoff(
                task_queue,
                task,
                retry_backoff_seconds=sched.retryBackoffSeconds,
                reason=f"lease_revoked:{reason}",
                now=now,
                extra_filter=lease_filter,
            )

        if task.lease is None:
            return False
        finalizer = AgentFinalizer(
            task_queue,
            self.crawl_ops,
            self.org_ops,
            self.crawl_config_ops,
            self.page_ops,
            self.coll_ops,
            self.event_webhook_ops,
        )
        finish = Finish(
            leaseId=task.lease.id,
            state="canceled" if task.desired.cancel else "failed",
            at=now,
        )
        if not await finalizer.stage(task, finish, reason=f"lease_revoked:{reason}"):
            return False
        if (
            await finalizer.resume(task.id, finish.id)
            and on_final_fail
            and not task.desired.cancel
        ):
            failed_task = await task_queue.get_task(task.id)
            if failed_task is not None:
                await on_final_fail(failed_task, reason)
        return True

    async def _expire_pause(
        self, queue: TaskQueue, task: CrawlTaskDoc, now: datetime
    ) -> bool:
        """Request a stop even when the paused container no longer emits progress."""
        limit = getattr(self.crawl_config_ops, "paused_expiry_delta", None)
        if (
            not isinstance(limit, timedelta)
            or task.lease is None
            or task.type != "crawl"
            or not task.desired.pause
            or task.desired.stop
            or task.desired.cancel
        ):
            return False
        if not await queue.mdb["crawls"].find_one(
            {"_id": task.crawlId, "oid": task.oid, "pausedAt": {"$lte": now - limit}},
            {"_id": 1},
        ):
            return False
        check_leadership()
        entry = TaskHistoryEntry(at=now, state="stopping", reason="pause_expired")
        result = await queue.coll.update_one(
            {
                "_id": task.id,
                "executor": "agent",
                "state": task.state,
                "lease.id": task.lease.id,
                "desired.pause": True,
                "desired.stop": False,
                "desired.cancel": False,
                "lastSeq": task.lastSeq,
            },
            {
                "$set": {
                    "state": "stopping",
                    "desired.stop": True,
                    "pauseExpired": True,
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

    # pylint: disable=too-many-locals,too-many-branches
    async def sweep_leases(
        self,
        first: Any = None,
        nodes_store: NodesStore | None = None,
        settings: Any = None,
        now: datetime | None = None,
        *,
        on_final_fail: Callable[[CrawlTaskDoc, str], Awaitable[None]] | None = None,
    ) -> int:
        """Sweep unacked assignments and expired/offline agent leases.

        Supports both ``sweep_leases(settings, now=now)`` and
        ``sweep_leases(task_queue, nodes_store, settings, now, on_final_fail=...)``.
        """
        if isinstance(first, TaskQueue) or (
            hasattr(first, "coll") and nodes_store is not None
        ):
            eff_tq: TaskQueue = first
            eff_nodes: NodesStore | None = nodes_store
            eff_settings = settings
        else:
            if self.task_queue is None:
                raise RuntimeError("AgentExecutor requires a TaskQueue")
            eff_tq = self.task_queue
            eff_nodes = nodes_store or self.nodes_store
            eff_settings = settings if settings is not None else first

        current_now = now or self.clock()
        sched = _sched_settings(eff_settings)
        swept = 0

        if eff_nodes is not None:
            await eff_nodes.sweep_offline_nodes(
                offline_after_seconds=sched.offlineAfterSeconds,
                now=current_now,
            )

        # 1. assigned past ackDeadline -> return to queued
        assigned_cursor = eff_tq.coll.find(
            {
                "executor": "agent",
                "state": "assigned",
                "$or": [
                    {"lease.ackDeadline": {"$lte": current_now}},
                    {"lease.expiresAt": {"$lte": current_now}},
                ],
            }
        )
        async for doc in assigned_cursor:
            check_leadership()
            task = CrawlTaskDoc.from_doc(doc)
            if await self._requeue_from_assigned(eff_tq, task, current_now):
                swept += 1

        # 2. running / pausing / stopping / paused tasks
        node_cache: dict[str, NodeDoc | None] = {}
        active_cursor = eff_tq.coll.find(
            {
                "executor": "agent",
                "state": {"$in": ["running", "pausing", "stopping", "paused"]},
            }
        )
        async for doc in active_cursor:
            task = CrawlTaskDoc.from_doc(doc)
            if task.state in ("paused", "pausing") and await self._expire_pause(
                eff_tq, task, current_now
            ):
                swept += 1
                continue
            node_id = task.nodeId
            if node_id and node_id not in node_cache:
                node_cache[node_id] = (
                    await eff_nodes.get_node(node_id) if eff_nodes is not None else None
                )
            node = node_cache.get(node_id) if node_id else None

            revoke_reason: str | None = None
            if node is None or node.revokedAt is not None:
                revoke_reason = "node_revoked"
            elif is_node_online(node, current_now, sched.offlineAfterSeconds):
                if task.lease is None or task.lease.expiresAt <= current_now:
                    revoke_reason = "lease_expired"
            else:
                grace = (
                    sched.pausedOfflineGraceSeconds
                    if task.state == "paused"
                    else sched.offlineGraceSeconds
                )
                if node.lastSeen is None:
                    if task.lease is None or task.lease.expiresAt <= current_now:
                        revoke_reason = "node_offline"
                else:
                    offline_since = node.lastSeen + timedelta(
                        seconds=sched.offlineAfterSeconds
                    )
                    if (current_now - offline_since).total_seconds() > grace:
                        revoke_reason = "node_offline"

            if revoke_reason is not None:
                check_leadership()
                if await self._revoke_and_retry_or_fail(
                    eff_tq,
                    task,
                    sched=sched,
                    reason=revoke_reason,
                    now=current_now,
                    on_final_fail=on_final_fail,
                ):
                    swept += 1

        return swept
