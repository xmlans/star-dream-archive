"""Docker-mode CrawlManager backed by MongoDB worker collections."""

import os
import secrets
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
import pymongo
import pymongo.errors
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from ..models import (
    TYPE_INDEX_JOB_TYPES,
    BgJobType,
    Crawl,
    CrawlConfig,
    ProfileBrowserMetadata,
    StorageRef,
)
from ..utils import dt_now
from . import dedupe
from .task_queue import ACTIVE_TASK_STATES

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

WORKER_JOBS_COLLECTION = "sd_worker_jobs"
WORKER_SCHEDULES_COLLECTION = "sd_worker_schedules"
FEATURE_UNAVAILABLE_DETAIL = "feature_unavailable_in_deploy_mode"


def _unavailable() -> HTTPException:
    return HTTPException(status_code=400, detail=FEATURE_UNAVAILABLE_DETAIL)


class DockerCrawlManager:  # pylint: disable=too-many-public-methods
    """CrawlManager implementation for Docker / external-node deployments."""

    def __init__(self, mdb: AsyncIOMotorDatabase | None = None) -> None:
        if mdb is None:
            # pylint: disable=import-outside-toplevel
            from ..db import init_db

            _, mdb = init_db()
        self.mdb = mdb
        self.worker_jobs = mdb[WORKER_JOBS_COLLECTION]
        self.worker_schedules = mdb[WORKER_SCHEDULES_COLLECTION]
        self.crawls = mdb["crawls"]
        self.crawl_tasks = mdb["sd_crawl_tasks"]

    # ========================================================================
    # Background Jobs (sd_worker_jobs)

    # pylint: disable=too-many-arguments
    async def _enqueue_worker_job(
        self,
        *,
        job_id: str,
        job_type: str,
        oid: str | None = None,
        crawl_type: str | None = None,
        crawl_id: str | None = None,
        coll_id: str | None = None,
        params: dict[str, Any] | None = None,
        run_at: datetime | None = None,
        reset_existing: bool = True,
    ) -> str:
        now = dt_now()
        doc_set: dict[str, Any] = {
            "jobType": job_type,
            "bgJobId": job_id,
            "state": "pending",
            "attempts": 0,
            "runAt": run_at or now,
            "startedAt": None,
            "finishedAt": None,
            "error": None,
        }
        if oid is not None:
            doc_set["oid"] = oid
        if crawl_type is not None:
            doc_set["crawlType"] = crawl_type
        if crawl_id is not None:
            doc_set["crawlId"] = crawl_id
        if coll_id is not None:
            doc_set["collId"] = coll_id
        if params is not None:
            doc_set["params"] = params

        query: dict[str, Any] = {"_id": job_id}
        if not reset_existing:
            query["state"] = {"$nin": ["pending", "running"]}

        try:
            await self.worker_jobs.find_one_and_update(
                query,
                {"$set": doc_set, "$setOnInsert": {"createdAt": now}},
                upsert=True,
                return_document=pymongo.ReturnDocument.AFTER,
            )
        except pymongo.errors.DuplicateKeyError:
            pass
        return job_id

    # pylint: disable=too-many-arguments
    async def run_copy_replicas_job(
        self,
        primary_storage: StorageRef,
        replica_storage: StorageRef,
        primary_endpoint: str,
        primary_bucket_suffix: str,
        replica_endpoint: str,
        replica_bucket_suffix: str,
        existing_job_id: str | None = None,
    ) -> str:
        """Queue a replica bucket copy job in ``sd_worker_jobs``."""
        job_type = BgJobType.COPY_REPLICAS.value
        job_id = existing_job_id or f"{job_type}-{secrets.token_hex(5)}"
        params: dict[str, Any] = {
            "primary_storage": str(primary_storage),
            "primary_storage_name": primary_storage.name,
            "primary_storage_custom": bool(primary_storage.custom),
            "primary_endpoint": primary_endpoint,
            "primary_bucket_suffix": primary_bucket_suffix,
            "replica_storage": str(replica_storage),
            "replica_storage_name": replica_storage.name,
            "replica_storage_custom": bool(replica_storage.custom),
            "replica_endpoint": replica_endpoint,
            "replica_bucket_suffix": replica_bucket_suffix,
        }
        return await self._enqueue_worker_job(
            job_id=job_id,
            job_type=job_type,
            params=params,
        )

    # pylint: disable=too-many-arguments
    async def run_delete_org_files_job(
        self,
        storage_ref: StorageRef,
        storage_endpoint: str,
        org_files_prefix: str,
        oid: str,
        delay_days: int,
        existing_job_id: str | None = None,
    ) -> tuple[str, str | None]:
        """Queue an org prefix deletion job (immediate or delayed)."""
        job_type = BgJobType.DELETE_ORG_FILES.value
        job_id = existing_job_id or f"{job_type}-{secrets.token_hex(5)}"
        params: dict[str, Any] = {
            "oid": oid,
            "storage_ref": str(storage_ref),
            "storage_ref_name": storage_ref.name,
            "storage_ref_custom": bool(storage_ref.custom),
            "storage_endpoint": storage_endpoint,
            "org_files_prefix": org_files_prefix,
        }
        now = dt_now()
        if delay_days > 0:
            run_at = now + timedelta(days=delay_days)
            schedule: str | None = f"delay:{delay_days}d"
        else:
            run_at = now
            schedule = None

        await self._enqueue_worker_job(
            job_id=job_id,
            job_type=job_type,
            oid=oid,
            params=params,
            run_at=run_at,
        )
        return job_id, schedule

    # pylint: disable=too-many-arguments
    async def run_delete_replica_job(
        self,
        oid: str,
        replica_storage: StorageRef,
        replica_file_path: str,
        replica_endpoint: str,
        delay_days: int = 0,
        existing_job_id: str | None = None,
    ) -> tuple[str, str | None]:
        """Queue a single replica file deletion job (immediate or delayed)."""
        job_type = BgJobType.DELETE_REPLICA.value
        job_id = existing_job_id or f"{job_type}-{secrets.token_hex(5)}"
        params: dict[str, Any] = {
            "oid": oid,
            "replica_storage": str(replica_storage),
            "replica_storage_name": replica_storage.name,
            "replica_storage_custom": bool(replica_storage.custom),
            "replica_file_path": replica_file_path,
            "replica_endpoint": replica_endpoint,
        }
        now = dt_now()
        if delay_days > 0:
            run_at = now + timedelta(days=delay_days)
            schedule: str | None = f"delay:{delay_days}d"
        else:
            run_at = now
            schedule = None

        await self._enqueue_worker_job(
            job_id=job_id,
            job_type=job_type,
            oid=oid,
            params=params,
            run_at=run_at,
        )
        return job_id, schedule

    async def run_delete_org_job(
        self,
        oid: str,
        existing_job_id: str | None = None,
    ) -> str:
        """Queue org deletion job."""
        job_id = existing_job_id or f"delete-org-{oid}-{secrets.token_hex(5)}"
        return await self._enqueue_worker_job(
            job_id=job_id,
            job_type=BgJobType.DELETE_ORG.value,
            oid=oid,
        )

    async def run_recalculate_org_stats_job(
        self,
        oid: str,
        existing_job_id: str | None = None,
    ) -> str:
        """Queue org stats recalculation job."""
        job_id = existing_job_id or f"org-stats-{oid}-{secrets.token_hex(5)}"
        return await self._enqueue_worker_job(
            job_id=job_id,
            job_type=BgJobType.RECALCULATE_ORG_STATS.value,
            oid=oid,
        )

    async def run_re_add_org_pages_job(
        self,
        oid: str,
        crawl_type: str | None = None,
        crawl_id: str | None = None,
        existing_job_id: str | None = None,
    ) -> str:
        """Queue job to re-add pages for an org or single crawl."""
        job_id = existing_job_id or f"org-pages-{oid}-{secrets.token_hex(5)}"
        return await self._enqueue_worker_job(
            job_id=job_id,
            job_type=BgJobType.READD_ORG_PAGES.value,
            oid=oid,
            crawl_type=crawl_type,
            crawl_id=crawl_id,
        )

    async def run_optimize_pages_job(
        self, existing_job_id: str | None = None, scale: int = 1
    ) -> str:
        """Queue page optimization migration job."""
        job_id = existing_job_id or f"optimize-pages-{secrets.token_hex(5)}"
        return await self._enqueue_worker_job(
            job_id=job_id,
            job_type=BgJobType.OPTIMIZE_PAGES.value,
            params={"scale": scale},
        )

    async def run_update_coll_stats_job(
        self,
        oid: str,
        collection_id: str,
        existing_job_id: str | None = None,
    ) -> str:
        """Queue collection stats update job."""
        job_id = existing_job_id or f"update-coll-{collection_id}"
        return await self._enqueue_worker_job(
            job_id=job_id,
            job_type=BgJobType.UPDATE_COLL_STATS.value,
            oid=oid,
            coll_id=collection_id,
            reset_existing=existing_job_id is not None,
        )

    async def run_postprocess_upload_job(
        self,
        oid: str,
        crawl_id: str,
        existing_job_id: str | None = None,
    ) -> str:
        """Queue upload post-processing job."""
        job_id = existing_job_id or f"postprocess-upload-{crawl_id}"
        return await self._enqueue_worker_job(
            job_id=job_id,
            job_type=BgJobType.POSTPROCESS_UPLOAD.value,
            oid=oid,
            crawl_type="upload",
            crawl_id=crawl_id,
            reset_existing=existing_job_id is not None,
        )

    async def get_running_background_job_count(self, labels: str) -> int:
        """Count pending or running worker jobs matching label selector."""
        parsed: dict[str, str] = {}
        for item in labels.split(","):
            key, sep, value = item.strip().partition("=")
            if sep and key:
                parsed[key.strip()] = value.strip()

        query: dict[str, Any] = {"state": {"$in": ["pending", "running"]}}
        if "btrix.org" in parsed:
            query["oid"] = parsed["btrix.org"]
        if "job_type" in parsed:
            query["jobType"] = parsed["job_type"]
        if "btrix.collid" in parsed:
            query["collId"] = parsed["btrix.collid"]

        return await self.worker_jobs.count_documents(query)

    async def has_job(self, name: str) -> bool:
        """Return True if a pending or running worker job exists for ``name``."""
        doc = await self.worker_jobs.find_one(
            {"_id": name, "state": {"$in": ["pending", "running"]}},
            {"_id": 1},
        )
        return doc is not None

    # ========================================================================
    # Cron Schedules (sd_worker_schedules)

    async def _upsert_schedule(
        self, job_name: str, job_type: str, cron_expr: str
    ) -> None:
        await self.worker_schedules.find_one_and_update(
            {"_id": job_name},
            {
                "$set": {
                    "jobType": job_type,
                    "cronExpr": cron_expr,
                },
                "$setOnInsert": {
                    "lastFireAt": None,
                    "nextFireAt": None,
                },
            },
            upsert=True,
            return_document=pymongo.ReturnDocument.AFTER,
        )

    async def ensure_cleanup_seed_file_cron_job_exists(self) -> None:
        """Register seed-file cleanup cron schedule."""
        job_schedule = os.environ.get("CLEANUP_JOB_CRON_SCHEDULE", "0 0 * * 0")
        await self._upsert_schedule(
            "cleanup-seed-files-cron",
            BgJobType.CLEANUP_SEED_FILES.value,
            job_schedule,
        )

    async def ensure_retry_stuck_uploads_cron_job_exists(self) -> None:
        """Register stuck-uploads retry cron schedule."""
        job_schedule = os.environ.get("RETRY_STUCK_UPLOADS_CRON_SCHEDULE", "0 * * * *")
        await self._upsert_schedule(
            "retry-stuck-uploads-cron",
            BgJobType.RETRY_STUCK_UPLOADS.value,
            job_schedule,
        )

    async def ensure_file_replication_cron_job_exists(
        self, replicas_configured: bool = False
    ) -> None:
        """Register or remove file-replication cron schedule."""
        job_id = "replicate-files-cron"
        if replicas_configured:
            job_schedule = os.environ.get(
                "REPLICATION_JOB_CRON_SCHEDULE", "0 */2 * * *"
            )
            await self._upsert_schedule(
                job_id,
                BgJobType.REPLICATE_FILES_CRON.value,
                job_schedule,
            )
            return

        await self.worker_schedules.delete_one({"_id": job_id})

    async def create_scheduled_deletion_job(
        self,
        job_id: str,
        job_type: str,
        params: dict[str, object],
        delay_days: int,
    ) -> tuple[str, str | None]:
        """Schedule a delayed replica or org-files deletion job."""
        if job_type not in (
            BgJobType.DELETE_REPLICA.value,
            BgJobType.DELETE_ORG_FILES.value,
        ):
            raise HTTPException(status_code=400, detail="invalid_job_type")

        run_at = dt_now() + timedelta(days=delay_days)
        schedule = f"delay:{delay_days}d"
        raw_oid = params.get("oid")
        oid = str(raw_oid) if raw_oid is not None else None
        await self._enqueue_worker_job(
            job_id=job_id,
            job_type=job_type,
            oid=oid,
            params=dict(params),
            run_at=run_at,
        )
        return job_id, schedule

    async def delete_scheduled_deletion_job(self, job_id: str) -> None:
        """Remove a scheduled (non-running) deletion job."""
        await self.worker_jobs.delete_one({"_id": job_id, "state": {"$ne": "running"}})

    # ========================================================================
    # Crawl Lifecycle Bridges / Stubs

    async def shutdown_crawl(
        self, crawl_id: str, graceful: bool = True
    ) -> dict[str, Any]:
        """Signal an active agent crawl task to stop or cancel."""
        desired_field = "desired.stop" if graceful else "desired.cancel"
        result = await self.crawl_tasks.update_one(
            {
                "crawlId": crawl_id,
                "executor": "agent",
                "state": {"$in": list(ACTIVE_TASK_STATES)},
            },
            {"$set": {desired_field: True}},
        )
        if result.matched_count == 0:
            return {"error": "Not Found"}
        return {"success": True}

    async def pause_resume_crawl(
        self, crawl_id: str, paused_at: datetime | None = None
    ) -> dict[str, Any]:
        """Signal an active crawl task to pause or resume."""
        await self.crawl_tasks.update_one(
            {
                "crawlId": crawl_id,
                "state": {"$in": list(ACTIVE_TASK_STATES)},
            },
            {"$set": {"desired.pause": bool(paused_at)}},
        )
        return {}

    async def reload_running_crawl_config(self, crawl_id: str) -> dict[str, Any]:
        """No-op in Docker mode."""
        return {}

    async def update_running_crawl_config(
        self, crawl_id: str, crawlconfig: CrawlConfig
    ) -> dict[str, Any]:
        """No-op in Docker mode."""
        return {}

    async def rollover_restart_crawl(self, crawl_id: str) -> dict[str, Any]:
        """No-op in Docker mode."""
        return {}

    async def scale_crawl(
        self, crawl_id: str, scale: int = 1, browser_windows: int = 1
    ) -> dict[str, Any]:
        """Live scaling is only available in Kubernetes mode."""
        raise _unavailable()

    async def update_scheduled_job(
        self, crawlconfig: CrawlConfig, userid: str | None = None
    ) -> str | None:
        """No-op: Docker worker polls ``crawl_configs`` directly."""
        return None

    async def delete_crawl_config_by_id(self, cid: str) -> None:
        """No-op in Docker mode."""
        return None

    async def delete_crawl_config_cron_jobs_for_org(self, oid_str: str) -> None:
        """No-op in Docker mode."""
        return None

    async def delete_crawl_jobs_for_org(self, oid_str: str) -> None:
        """No-op in Docker mode."""
        return None

    async def delete_profile_jobs_for_org(self, oid_str: str) -> None:
        """No-op in Docker mode."""
        return None

    async def delete_k8s_resources_for_org(self, oid_str: str) -> None:
        """No-op in Docker mode."""
        return None

    async def add_org_storage(
        self, storage: StorageRef, string_data: dict[str, str], oid: str
    ) -> None:
        """No-op in Docker mode."""
        return None

    async def remove_org_storage(self, storage: StorageRef, oid: str) -> bool:
        """No-op in Docker mode."""
        return True

    async def validate_k8s_obj_exists(self, obj_type: str, name: str) -> bool:
        """No K8s objects exist in Docker mode."""
        return False

    def get_redis_url(self, obj_id: str) -> str:
        """No per-crawl Redis service in Docker mode."""
        return ""

    async def get_redis_client(self, redis_url: str) -> None:
        """No per-crawl Redis client in Docker mode."""
        return None

    async def delete_dedupe_index_resources(self, oid: str, coll_id: str) -> None:
        """The worker removes the rows once the collection has no index state."""
        await dedupe.enqueue(self.mdb, UUID(coll_id))

    # ========================================================================
    # K8s-only features

    # pylint: disable=too-many-arguments
    async def run_profile_browser(
        self,
        userid: str,
        oid: str,
        url: str,
        storage: StorageRef,
        crawler_channel: str,
        crawler_image: str,
        image_pull_policy: str,
        baseprofile: str = "",
        profile_filename: str = "",
        profileid: str = "",
        proxy_id: str = "",
    ) -> str:
        """Profile browser requires Kubernetes."""
        raise _unavailable()

    async def keep_alive_profile_browser(
        self, browserid: str, committing: str = ""
    ) -> None:
        """Profile browser requires Kubernetes."""
        raise _unavailable()

    async def get_profile_browser_metadata(
        self, browserid: str
    ) -> ProfileBrowserMetadata:
        """Profile browser requires Kubernetes."""
        raise _unavailable()

    async def delete_profile_browser(self, browserid: str) -> bool:
        """Profile browser requires Kubernetes."""
        raise _unavailable()

    async def create_qa_crawl_job(
        self,
        crawl: Crawl,
        storage: StorageRef,
        userid: str,
        storage_filename: str,
        qa_source: str,
    ) -> str:
        """QA crawl jobs require Kubernetes."""
        raise _unavailable()

    # pylint: disable=too-many-arguments
    async def run_index_import_job(
        self,
        coll_id: str,
        oid: str,
        image: str,
        image_pull_policy: str,
        job_type: TYPE_INDEX_JOB_TYPES,
        crawl_id: str | None = None,
    ) -> str:
        """Queue the collection. The worker works out what changed by itself."""
        await dedupe.enqueue(self.mdb, UUID(coll_id), rebuild=job_type == "purge")
        return f"dedupe-index-{coll_id}"

    # pylint: disable=too-many-arguments
    async def create_crawl_job(
        self,
        crawlconfig: CrawlConfig,
        storage: StorageRef,
        userid: str,
        warc_prefix: str,
        storage_filename: str,
        profile_filename: str,
        profileid: str,
        is_single_page: bool,
        seed_file_id: str,
    ) -> str:
        """K8s crawl job creation is unavailable in Docker mode."""
        raise _unavailable()
