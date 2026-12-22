"""Task scheduler loop and settings models (design section 3.3-3.4)."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..models import RUNNING_AND_WAITING_STATES
from ..utils import dt_now
from . import dedupe
from .audit import AuditLog
from .executors.agent import AgentExecutor
from .executors.k8s import K8sExecutor
from .runtime import DeployMode, get_deploy_mode
from .settings import ExecutorPreference, SchedulerSettings, SettingsStore
from .storage_select import StorageSelectionError
from .task_queue import CrawlTaskDoc, TaskExecutor, TaskQueue, WaitReason
from .worker_jobs import WorkerContext, check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


async def get_scheduler_settings(settings_store: SettingsStore) -> SchedulerSettings:
    """Read the same validated settings used by the API and worker."""
    return (await settings_store.get_system()).scheduler


async def update_scheduler_settings(
    settings_store: SettingsStore, fields: dict[str, Any]
) -> SchedulerSettings:
    """Merge ``fields`` into ``sd_settings[_id="system"].scheduler``."""
    return (await settings_store.update_system({"scheduler": fields})).scheduler


@dataclass
class SchedulerTickStats:
    """Counts produced by one scheduler round."""

    dispatched: int = 0
    waiting: int = 0
    skipped: int = 0


def _requires_k8s(task: CrawlTaskDoc, deploy_mode: DeployMode) -> bool:
    req = task.requirements
    if req.dedupe and deploy_mode == DeployMode.K8S:
        # The index is a kvrocks pod that external nodes cannot reach.
        return True
    return bool(req.qa or req.proxy or task.type == "qa")


def _requirements_possible(
    task: CrawlTaskDoc, *, deploy_mode: DeployMode, settings: SchedulerSettings
) -> bool:
    if _requires_k8s(task, deploy_mode):
        if deploy_mode != DeployMode.K8S:
            return False
        if not settings.k8sExecutorEnabled:
            return False
        if settings.executorPreference == "nodes_only":
            return False
    if task.requirements.nodeId and settings.executorPreference == "k8s_only":
        return False
    return True


def _choose_executor(
    preference: ExecutorPreference, *, k8s_ok: bool, agent_node: Any
) -> TaskExecutor | None:
    if preference == "k8s_only":
        return "k8s" if k8s_ok else None
    if preference == "nodes_only":
        return "agent" if agent_node is not None else None
    if preference == "prefer_k8s":
        if k8s_ok:
            return "k8s"
        return "agent" if agent_node is not None else None
    # default: prefer_nodes
    if agent_node is not None:
        return "agent"
    return "k8s" if k8s_ok else None


class Scheduler:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """Global task scheduler dispatching queued tasks to k8s or agent nodes."""

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        task_queue: TaskQueue,
        settings_store: SettingsStore,
        storage_ops: Any,
        org_ops: Any,
        crawl_ops: Any,
        crawl_config_ops: Any,
        crawl_manager: Any,
        *,
        k8s_executor: K8sExecutor | None = None,
        agent_executor: Any = None,
        deploy_mode: DeployMode | None = None,
        clock: Callable[[], datetime] = dt_now,
    ):
        self.mdb = mdb
        self.task_queue = task_queue
        self.settings_store = settings_store
        self.storage_ops = storage_ops
        self.org_ops = org_ops
        self.crawl_ops = crawl_ops
        self.crawl_config_ops = crawl_config_ops
        self.crawl_manager = crawl_manager
        self.k8s_executor = k8s_executor or K8sExecutor()
        self.agent_executor = agent_executor
        self.deploy_mode = deploy_mode
        self.clock = clock

    async def _select_bucket(self, task: CrawlTaskDoc, org: Any) -> str:
        registry = self.storage_ops.registry
        if not registry.is_loaded():
            if not getattr(org, "storage", None):
                raise StorageSelectionError("no_storage_available")
            return org.storage.name
        if (task.attempt or task.storageId) and task.type == "crawl":
            # A canceled preparation may already have pinned this crawl's
            # storage. record_crawl_storage is first-write-wins.
            recorded = await self.storage_ops.get_recorded_crawl_storage(task.crawlId)
            if recorded is not None:
                await registry.require_writable(recorded.name)
                return recorded.name
        if task.type == "crawl" and task.requirements.needsProfile and task.cid:
            crawlconfig = await self.crawl_config_ops.get_crawl_config(
                task.cid, task.oid
            )
            profile_storage = await self.crawl_config_ops.profiles.get_profile_storage(
                crawlconfig.profileid, org
            )
            if profile_storage and not profile_storage.custom:
                await registry.require_writable(profile_storage.name)
                return profile_storage.name
        return await registry.select_primary(task.oid, "crawl")

    async def _mark_wait(
        self, task: CrawlTaskDoc, reason: WaitReason, now: datetime
    ) -> None:
        check_leadership()
        await self.task_queue.set_wait_reason(task.id, reason, now=now)

    async def _fail_crawl_on_dispatch_error(
        self, claimed: CrawlTaskDoc, now: datetime
    ) -> None:
        if claimed.type == "qa" and claimed.qaSourceCrawlId:
            if hasattr(self.crawl_ops, "update_crawl_state_if_allowed"):
                await self.crawl_ops.update_crawl_state_if_allowed(
                    claimed.qaSourceCrawlId,
                    True,
                    state="failed",
                    allowed_from=RUNNING_AND_WAITING_STATES,
                    finished=now,
                )
            else:
                await self.mdb["crawls"].update_one(
                    {
                        "_id": claimed.qaSourceCrawlId,
                        "qa.id": claimed.crawlId,
                        "qa.state": {"$in": list(RUNNING_AND_WAITING_STATES)},
                    },
                    {"$set": {"qa.state": "failed", "qa.finished": now}},
                )
        elif claimed.type == "crawl":
            if hasattr(self.crawl_ops, "update_crawl_state_if_allowed"):
                updated = await self.crawl_ops.update_crawl_state_if_allowed(
                    claimed.crawlId,
                    False,
                    state="failed",
                    allowed_from=RUNNING_AND_WAITING_STATES,
                    finished=now,
                )
            else:
                res = await self.mdb["crawls"].update_one(
                    {
                        "_id": claimed.crawlId,
                        "type": "crawl",
                        "state": {"$in": list(RUNNING_AND_WAITING_STATES)},
                    },
                    {"$set": {"state": "failed", "finished": now}},
                )
                updated = bool(res.matched_count)
            if updated:
                await dedupe.abandon(self.mdb, claimed.crawlId)
            if (
                updated
                and claimed.cid
                and hasattr(self.crawl_config_ops, "stats_recompute_last")
            ):
                await self.crawl_config_ops.stats_recompute_last(claimed.cid, 0, 1, 0)

    # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    async def tick(self) -> SchedulerTickStats:
        """Run one scheduling round."""
        stats = SchedulerTickStats()
        now = self.clock()
        settings = await get_scheduler_settings(self.settings_store)
        mode = self.deploy_mode or get_deploy_mode()

        if self.agent_executor is not None:
            await self.agent_executor.sweep_leases(settings, now=now)

        queued = await self.task_queue.list_queued_due(now=now)
        if not queued:
            return stats

        if settings.dispatchPaused:
            for task in queued:
                check_leadership()
                await self._mark_wait(task, "dispatch_paused", now)
                stats.waiting += 1
            return stats

        if not self.storage_ops.registry.has_refreshed():
            stats.skipped = len(queued)
            return stats

        active_total = await self.task_queue.count_active()
        running_k8s = await self.task_queue.count_active(executor="k8s")
        org_active_cache: dict[UUID, int] = {}
        org_cache: dict[UUID, Any] = {}

        for task in queued:
            check_leadership()

            if (
                settings.globalMaxConcurrent > 0
                and active_total >= settings.globalMaxConcurrent
            ):
                await self._mark_wait(task, "global_limit", now)
                stats.waiting += 1
                continue

            org = org_cache.get(task.oid)
            if org is None:
                org = await self.org_ops.get_org_by_id(task.oid)
                org_cache[task.oid] = org

            org_max = org.quotas.maxConcurrentCrawls or 0
            org_active = org_active_cache.get(task.oid)
            if org_max > 0:
                if org_active is None:
                    org_active = await self.task_queue.count_active(oid=task.oid)
                    org_active_cache[task.oid] = org_active
                if org_active >= org_max:
                    await self._mark_wait(task, "org_limit", now)
                    stats.waiting += 1
                    continue

            if not _requirements_possible(task, deploy_mode=mode, settings=settings):
                await self._mark_wait(task, "requirements_unmet", now)
                stats.waiting += 1
                continue

            try:
                storage_id = await self._select_bucket(task, org)
            except StorageSelectionError:
                await self._mark_wait(task, "no_storage_capacity", now)
                stats.waiting += 1
                continue

            k8s_ok = self.k8s_executor.can_accept(
                task,
                deploy_mode=mode,
                settings=settings,
                running_k8s_count=running_k8s,
            )
            agent_node = None
            if self.agent_executor is not None and not _requires_k8s(task, mode):
                agent_node = await self.agent_executor.select_node(task, settings)

            chosen = _choose_executor(
                settings.executorPreference, k8s_ok=k8s_ok, agent_node=agent_node
            )
            if chosen is None:
                await self._mark_wait(task, "no_executor", now)
                stats.waiting += 1
                continue

            # Storage selection and node lookup can outlast the worker term.
            # The subsequent conditional claim belongs to this task attempt.
            check_leadership()
            if chosen == "k8s":
                claimed = await self.task_queue.claim_next_for_k8s(
                    task.id,
                    storage_id=storage_id,
                    expected_attempt=task.attempt,
                    now=now,
                )
                if claimed is None:
                    stats.skipped += 1
                    continue
                try:
                    await self.k8s_executor.dispatch(
                        claimed,
                        storage_id,
                        task_queue=self.task_queue,
                        storage_ops=self.storage_ops,
                        crawl_manager=self.crawl_manager,
                        crawl_config_ops=self.crawl_config_ops,
                        org_ops=self.org_ops,
                        crawl_ops=self.crawl_ops,
                    )
                # pylint: disable=broad-exception-caught
                except Exception:
                    logger.exception(
                        "sd_scheduler_k8s_dispatch_failed",
                        task_id=str(claimed.id),
                        crawl_id=claimed.crawlId,
                    )
                    terminal = await self.task_queue.mark_task_terminal(
                        claimed.crawlId,
                        "failed",
                        reason="dispatch_error",
                        now=now,
                        expected_attempt=claimed.attempt,
                    )
                    if terminal is not None:
                        await self._fail_crawl_on_dispatch_error(claimed, now)
                    stats.skipped += 1
                    continue
                active_total += 1
                running_k8s += 1
                if org_active is not None:
                    org_active_cache[task.oid] = org_active + 1
                stats.dispatched += 1
            else:
                dispatched = await self.agent_executor.dispatch(
                    task,
                    node=agent_node,
                    storage_id=storage_id,
                    settings=settings,
                    now=now,
                )
                if not dispatched:
                    stats.skipped += 1
                    continue
                active_total += 1
                if org_active is not None:
                    org_active_cache[task.oid] = org_active + 1
                stats.dispatched += 1

        return stats


async def run_scheduler_tick(
    ctx: WorkerContext,
    *,
    agent_executor: Any = None,
) -> None:
    """Periodic worker job entry point (3s interval)."""
    check_leadership()
    task_queue = TaskQueue(ctx.mdb, AuditLog(ctx.mdb))
    if agent_executor is None:
        agent_executor = AgentExecutor(
            ctx.mdb,
            task_queue,
            settings_store=ctx.storage_ops.sd_settings,
            storage_ops=ctx.storage_ops,
            org_ops=ctx.org_ops,
            crawl_ops=ctx.crawl_ops,
            crawl_config_ops=ctx.crawl_ops.crawl_configs,
            page_ops=ctx.page_ops,
            coll_ops=ctx.coll_ops,
            event_webhook_ops=ctx.crawl_ops.event_webhook_ops,
        )
    scheduler = Scheduler(
        ctx.mdb,
        task_queue,
        ctx.storage_ops.sd_settings,
        ctx.storage_ops,
        ctx.org_ops,
        ctx.crawl_ops,
        ctx.crawl_ops.crawl_configs,
        ctx.crawl_manager,
        agent_executor=agent_executor,
    )
    await scheduler.tick()
