"""Kubernetes executor for ``sd_crawl_tasks``."""

import asyncio
from typing import Any

import structlog

from ...models import StorageRef
from ...utils import scale_from_browser_windows
from ..runtime import DeployMode
from ..task_queue import CrawlTaskDoc, TaskQueue
from ..worker_jobs import check_leadership

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


class K8sExecutor:
    """Dispatches crawl tasks as k8s ``CrawlJob`` custom resources."""

    @staticmethod
    def can_accept(
        task: CrawlTaskDoc,
        *,
        deploy_mode: DeployMode | str,
        settings: Any,
        running_k8s_count: int,
    ) -> bool:
        """Return True when k8s can accept ``task`` under current settings."""
        if str(deploy_mode) != DeployMode.K8S.value:
            return False
        if not getattr(settings, "k8sExecutorEnabled", True):
            return False
        max_concurrent = int(getattr(settings, "k8sMaxConcurrent", 0) or 0)
        if 0 < max_concurrent <= running_k8s_count:
            return False
        # nodeId pinning requires an agent node
        if task.requirements.nodeId:
            return False
        return True

    async def dispatch(  # pylint: disable=too-many-arguments
        self,
        task: CrawlTaskDoc,
        storage_id: str,
        *,
        storage_ops: Any,
        crawl_manager: Any,
        crawl_config_ops: Any,
        org_ops: Any,
        crawl_ops: Any,
        profile_ops: Any = None,
        task_queue: TaskQueue | None = None,
    ) -> str:
        """Release only claims known never to have reached the Kubernetes API."""
        try:
            check_leadership()
            params = await self._prepare(
                task,
                storage_id,
                crawl_manager=crawl_manager,
                storage_ops=storage_ops,
                crawl_config_ops=crawl_config_ops,
                org_ops=org_ops,
                crawl_ops=crawl_ops,
                profile_ops=profile_ops,
            )
            check_leadership()
            if task_queue is not None and task.type == "crawl":
                await task_queue.mdb["crawls"].update_one(
                    {"_id": task.crawlId},
                    {
                        "$set": {
                            "sdTaskId": str(task.id),
                            "sdExecutor": "k8s",
                            "sdNodeId": None,
                            "sdLeaseId": None,
                        }
                    },
                )
                check_leadership()
        except asyncio.CancelledError:
            if task_queue is not None:
                try:
                    await task_queue.release_unsubmitted(task)
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.exception("sd_dispatch_release_failed", task_id=str(task.id))
            raise
        # A cancellation here can leave a live CrawlJob. Never retry blindly.
        return await crawl_manager.new_crawl_job(**params)

    @staticmethod
    # pylint: disable=too-many-arguments,too-many-locals
    async def _prepare(
        task: CrawlTaskDoc,
        storage_id: str,
        *,
        storage_ops: Any,
        crawl_manager: Any,
        crawl_config_ops: Any,
        org_ops: Any,
        crawl_ops: Any,
        profile_ops: Any = None,
    ) -> dict[str, Any]:
        """Build arguments for a CrawlJob without CronJob ownerReferences."""
        storage_ref = StorageRef(name=storage_id)
        await storage_ops.ensure_storage_secret(storage_ref)

        org = await org_ops.get_org_by_id(task.oid)
        await crawl_manager.has_storage_secret(
            storage_ref.get_storage_secret_name(str(task.oid))
        )

        if task.type == "qa":
            if not task.qaSourceCrawlId:
                raise ValueError(f"QA task {task.id} missing qaSourceCrawlId")
            crawl = await crawl_ops.get_crawl(task.qaSourceCrawlId, org)
            userid = str(crawl.qa.userid if crawl.qa else crawl.userid)
            storage_filename = crawl_config_ops.default_filename_template
            return {
                "cid": str(crawl.cid),
                "userid": userid,
                "oid": str(task.oid),
                "storage": str(storage_ref),
                "crawler_channel": crawl.crawlerChannel,
                "scale": 1,
                "browser_windows": 0,
                "crawl_timeout": 0,
                "max_crawl_size": 0,
                "manual": True,
                "crawl_id": task.crawlId,
                "warc_prefix": "qa",
                "storage_filename": storage_filename,
                "qa_source": task.qaSourceCrawlId,
            }

        if task.cid is None:
            raise ValueError(f"Crawl task {task.id} missing cid")

        check_leadership()
        await storage_ops.record_crawl_storage(task.crawlId, storage_ref)
        crawlconfig = await crawl_config_ops.get_crawl_config(task.cid, task.oid)

        crawl_doc: dict[str, Any] = {}
        try:
            crawl_doc = await crawl_ops.get_crawl_raw(task.crawlId, org, "crawl")
        # pylint: disable=broad-exception-caught
        except Exception:
            pass

        userid = str(
            crawl_doc.get("userid")
            or crawlconfig.lastStartedBy
            or crawlconfig.modifiedBy
            or crawlconfig.createdBy
            or ""
        )
        manual = bool(crawl_doc.get("manual", True))

        if crawlconfig.profileid:
            prof_ops = profile_ops or crawl_config_ops.profiles
            (
                profile_filename,
                proxy_id,
                _,
            ) = await prof_ops.get_profile_filename_proxy_channel(
                crawlconfig.profileid, org
            )
            proxy_id = proxy_id or ""
        else:
            profile_filename = ""
            proxy_id = crawlconfig.proxyId or ""

        warc_prefix = crawl_config_ops.get_warc_prefix(org, crawlconfig)
        storage_filename = (
            crawlconfig.crawlFilenameTemplate
            or crawl_config_ops.default_filename_template
        )
        scale = scale_from_browser_windows(crawlconfig.browserWindows)

        return {
            "cid": str(crawlconfig.id),
            "userid": userid,
            "oid": str(crawlconfig.oid),
            "storage": str(storage_ref),
            "crawler_channel": crawlconfig.crawlerChannel or "default",
            "scale": scale,
            "browser_windows": crawlconfig.browserWindows,
            "crawl_timeout": crawlconfig.crawlTimeout,
            "max_crawl_size": crawlconfig.maxCrawlSize,
            "manual": manual,
            "crawl_id": task.crawlId,
            "warc_prefix": warc_prefix,
            "storage_filename": storage_filename,
            "profile_filename": profile_filename or "",
            "profileid": str(crawlconfig.profileid) if crawlconfig.profileid else "",
            "proxy_id": proxy_id,
            "dedupe_coll_id": (
                str(crawlconfig.dedupeCollId) if crawlconfig.dedupeCollId else ""
            ),
            "is_single_page": crawl_config_ops.is_single_page(crawlconfig.config),
            "seed_file_id": (
                str(crawlconfig.config.seedFileId)
                if crawlconfig.config.seedFileId
                else ""
            ),
        }
