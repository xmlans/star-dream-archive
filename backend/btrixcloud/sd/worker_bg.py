"""Docker-mode worker jobs: background jobs, schedules, and workflow crons."""

import asyncio
import importlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import structlog
import pymongo
import pymongo.errors
from fastapi import HTTPException
from pydantic import ValidationError

from ..models import (
    BgJobExitCode,
    BgJobType,
    CrawlConfig,
    S3Storage,
    StorageRef,
)
from ..utils import dt_now
from .cron import CronError, last_fire
from .docker_crawl_manager import (
    WORKER_JOBS_COLLECTION,
    WORKER_SCHEDULES_COLLECTION,
)
from .locks import LOCKS_COLLECTION
from .storage_io import (
    copy_object,
    delete_object,
    delete_prefix,
    head_size,
    s3_client,
    split_storage,
)
from .storage_select import StorageSelectionError
from .task_queue import TaskQueue, TaskRequirements
from .worker_jobs import (
    ERROR_TEXT_LIMIT,
    PeriodicJob,
    WorkerContext,
    check_leadership,
)

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

MAX_JOB_ATTEMPTS = 3
BASE_RETRY_BACKOFF_SECONDS = 30
WORKFLOW_CRON_WINDOW = timedelta(seconds=120)
WORKER_SCHEDULE_CATCHUP_WINDOW = timedelta(hours=1)

STANDARD_BG_JOB_TYPES: frozenset[str] = frozenset(
    {
        BgJobType.OPTIMIZE_PAGES.value,
        BgJobType.CLEANUP_SEED_FILES.value,
        BgJobType.RETRY_STUCK_UPLOADS.value,
        BgJobType.REPLICATE_FILES_CRON.value,
        BgJobType.DELETE_ORG.value,
        BgJobType.RECALCULATE_ORG_STATS.value,
        BgJobType.READD_ORG_PAGES.value,
        BgJobType.UPDATE_COLL_STATS.value,
        BgJobType.POSTPROCESS_UPLOAD.value,
    }
)

BgRunner = Callable[..., Awaitable[int]]


def _utc(dt_val: datetime) -> datetime:
    if dt_val.tzinfo is None:
        return dt_val.replace(tzinfo=UTC)
    return dt_val.astimezone(UTC)


def _build_ops_tuple(ctx: WorkerContext) -> tuple[Any, ...]:
    """Build an ``init_ops()``-shaped 18-tuple backed by ``WorkerContext``."""
    crawl_config_ops = (
        getattr(ctx, "crawl_config_ops", None)
        or getattr(ctx.crawl_ops, "crawl_configs", None)
        or getattr(ctx.org_ops, "crawl_config_ops", None)
    )
    user_manager = ctx.user_manager or getattr(ctx.org_ops, "user_manager", None)
    file_ops = getattr(ctx.org_ops, "file_ops", None) or getattr(
        crawl_config_ops, "file_ops", None
    )
    profile_ops = getattr(ctx.org_ops, "profile_ops", None) or getattr(
        ctx.background_job_ops, "profile_ops", None
    )
    event_webhook_ops = getattr(ctx.crawl_ops, "event_webhook_ops", None) or getattr(
        ctx.coll_ops, "event_webhook_ops", None
    )
    crawl_log_ops = getattr(ctx.crawl_ops, "crawl_log_ops", None) or getattr(
        ctx.base_crawl_ops, "crawl_log_ops", None
    )
    upload_ops = getattr(ctx, "upload_ops", None) or getattr(
        ctx.org_ops, "upload_ops", None
    )
    if (
        upload_ops is None
        and ctx.base_crawl_ops is not None
        and hasattr(ctx.base_crawl_ops, "crawl_log_ops")
        and ctx.mdb is not None
    ):
        # pylint: disable=import-outside-toplevel
        from ..uploads import UploadOps

        upload_ops = UploadOps(
            ctx.mdb,
            cast(
                Any, user_manager or getattr(ctx.base_crawl_ops, "user_manager", None)
            ),
            cast(Any, ctx.org_ops or getattr(ctx.base_crawl_ops, "orgs", None)),
            cast(
                Any,
                crawl_config_ops or getattr(ctx.base_crawl_ops, "crawl_configs", None),
            ),
            cast(Any, ctx.coll_ops or getattr(ctx.base_crawl_ops, "colls", None)),
            cast(
                Any, ctx.storage_ops or getattr(ctx.base_crawl_ops, "storage_ops", None)
            ),
            cast(
                Any,
                event_webhook_ops
                or getattr(ctx.base_crawl_ops, "event_webhook_ops", None),
            ),
            cast(
                Any,
                ctx.background_job_ops
                or getattr(ctx.base_crawl_ops, "background_job_ops", None),
            ),
            cast(Any, crawl_log_ops),
        )
        if ctx.page_ops is not None:
            upload_ops.set_page_ops(ctx.page_ops)

    invite_ops = getattr(ctx.org_ops, "invite_ops", None)
    dbclient = getattr(ctx.mdb, "client", None)
    return (
        ctx.org_ops,
        crawl_config_ops,
        ctx.base_crawl_ops,
        ctx.crawl_ops,
        upload_ops,
        ctx.page_ops,
        ctx.coll_ops,
        profile_ops,
        ctx.storage_ops,
        ctx.background_job_ops,
        event_webhook_ops,
        user_manager,
        invite_ops,
        file_ops,
        crawl_log_ops,
        ctx.crawl_manager,
        dbclient,
        ctx.mdb,
    )


def _storage_ref_from_params(
    params: dict[str, Any], name_key: str, custom_key: str, raw_key: str
) -> StorageRef:
    name = params.get(name_key)
    if name:
        return StorageRef(name=str(name), custom=bool(params.get(custom_key, False)))
    raw = params.get(raw_key)
    if raw:
        return StorageRef(str(raw))
    raise ValueError(f"missing storage reference in job params ({raw_key})")


def _strip_bucket_and_prefix(storage: S3Storage, path: str) -> str:
    _, bucket, prefix = split_storage(storage)
    full_prefix = f"{bucket}/{prefix}"
    if full_prefix and path.startswith(full_prefix):
        return path[len(full_prefix) :]
    if bucket and path.startswith(f"{bucket}/"):
        return path[len(bucket) + 1 :]
    return path


async def _resolve_s3_storage(
    ctx: WorkerContext, ref: StorageRef, oid: str | None
) -> S3Storage:
    storage_ops = ctx.storage_ops
    if storage_ops is None:
        raise RuntimeError("storage_ops unavailable")
    if ref.custom:
        if not oid or ctx.org_ops is None:
            raise RuntimeError("org_ops and oid required for custom storage")
        org = await ctx.org_ops.get_org_by_id(UUID(str(oid)))
        return storage_ops.get_org_storage_by_ref(org, ref)
    if hasattr(storage_ops, "get_default_s3_storage"):
        return storage_ops.get_default_s3_storage(ref)
    s3_storage = storage_ops.registry.get_s3_storage(ref.name)
    if s3_storage is None:
        raise KeyError(f"Storage ref {ref.name} not found")
    return s3_storage


async def _run_delete_replica(ctx: WorkerContext, job: dict[str, Any]) -> None:
    params = job.get("params") or {}
    ref = _storage_ref_from_params(
        params, "replica_storage_name", "replica_storage_custom", "replica_storage"
    )
    replica_file_path = str(params.get("replica_file_path") or "")
    if not replica_file_path:
        raise ValueError("missing replica_file_path")
    oid = params.get("oid") or job.get("oid")

    if ctx.storage_ops is not None and hasattr(ctx.storage_ops, "delete_object"):
        check_leadership()
        await ctx.storage_ops.delete_object(ref, replica_file_path)
        return

    s3_storage = await _resolve_s3_storage(ctx, ref, str(oid) if oid else None)
    key = _strip_bucket_and_prefix(s3_storage, replica_file_path)
    check_leadership()
    await delete_object(s3_storage, key)


async def _run_delete_org_files(ctx: WorkerContext, job: dict[str, Any]) -> None:
    params = job.get("params") or {}
    ref = _storage_ref_from_params(
        params, "storage_ref_name", "storage_ref_custom", "storage_ref"
    )
    org_files_prefix = str(params.get("org_files_prefix") or "")
    oid = params.get("oid") or job.get("oid")
    if not org_files_prefix and oid:
        org_files_prefix = f"{oid}/"

    if ctx.storage_ops is not None and hasattr(ctx.storage_ops, "delete_prefix"):
        check_leadership()
        await ctx.storage_ops.delete_prefix(ref, org_files_prefix)
        return

    s3_storage = await _resolve_s3_storage(ctx, ref, str(oid) if oid else None)
    sub_prefix = _strip_bucket_and_prefix(s3_storage, org_files_prefix)
    if not sub_prefix.endswith("/"):
        sub_prefix += "/"
    check_leadership()
    await delete_prefix(s3_storage, sub_prefix)


async def _run_copy_replicas(ctx: WorkerContext, job: dict[str, Any]) -> None:
    params = job.get("params") or {}
    primary_ref = _storage_ref_from_params(
        params, "primary_storage_name", "primary_storage_custom", "primary_storage"
    )
    replica_ref = _storage_ref_from_params(
        params, "replica_storage_name", "replica_storage_custom", "replica_storage"
    )
    primary_s3 = await _resolve_s3_storage(ctx, primary_ref, None)
    replica_s3 = await _resolve_s3_storage(ctx, replica_ref, None)

    async with s3_client(primary_s3) as (client, bucket, prefix):
        continuation_token: str | None = None
        while True:
            check_leadership()
            kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token
            page = await client.list_objects_v2(**kwargs)
            for obj in page.get("Contents", []):
                key = str(obj["Key"])
                filename = key[len(prefix) :] if key.startswith(prefix) else key
                if not filename:
                    continue
                target_size = await head_size(replica_s3, filename)
                if target_size is None or target_size != int(obj.get("Size", 0)):
                    check_leadership()
                    await copy_object(primary_s3, replica_s3, filename)
            if not page.get("IsTruncated"):
                break
            continuation_token = page.get("NextContinuationToken")


async def _finalize_bg_job_record(
    ctx: WorkerContext,
    *,
    job_id: str,
    job_type: str,
    success: bool,
    started: datetime | None,
    finished: datetime,
    oid: str | None,
) -> None:
    oid_uuid = UUID(oid) if oid else None
    if ctx.background_job_ops is not None:
        try:
            await ctx.background_job_ops.job_finished(
                job_id,
                job_type,
                success=success,
                finished=finished,
                started=started,
                oid=oid_uuid,
            )
            return
        except HTTPException as exc:
            if exc.status_code != 404:
                logger.warning(
                    "docker_bg_job_finalize_http_error",
                    job_id=job_id,
                    status=exc.status_code,
                    detail=exc.detail,
                )
                return
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("docker_bg_job_finalize_failed", job_id=job_id)
            return

    if ctx.mdb is not None:
        query: dict[str, Any] = {"_id": job_id}
        if oid_uuid is not None:
            query["oid"] = oid_uuid
        await ctx.mdb["jobs"].update_one(
            query,
            {"$set": {"finished": finished, "success": success}},
        )


async def _recover_interrupted_jobs(ctx: WorkerContext, now: datetime) -> None:
    """Requeue jobs whose worker stopped before recording a result.

    Only the leader runs jobs, one at a time, so a job still marked running
    between two claims has no runner. Interruptions count as attempts: a job
    that kills the worker must not run forever.
    """
    jobs_coll = ctx.mdb[WORKER_JOBS_COLLECTION]
    async for job in jobs_coll.find({"state": "running"}):
        check_leadership()
        job_id = str(job["_id"])
        attempts = int(job.get("attempts") or 1)
        failed = attempts >= MAX_JOB_ATTEMPTS
        changes: dict[str, Any] = {"error": "interrupted"}
        if failed:
            changes.update(state="failed", finishedAt=now)
        else:
            changes.update(state="pending", runAt=now, startedAt=None)
        result = await jobs_coll.update_one(
            {"_id": job["_id"], "state": "running", "attempts": job.get("attempts")},
            {"$set": changes},
        )
        if not result.matched_count:
            continue
        logger.warning(
            "docker_worker_job_interrupted",
            job_id=job_id,
            job_type=job.get("jobType"),
            attempts=attempts,
            failed=failed,
        )
        if failed:
            await _finalize_bg_job_record(
                ctx,
                job_id=str(job.get("bgJobId") or job_id),
                job_type=str(job.get("jobType", "")),
                success=False,
                started=job.get("startedAt"),
                finished=now,
                oid=str(job["oid"]) if job.get("oid") is not None else None,
            )


# pylint: disable=too-many-locals,too-many-branches
async def process_worker_jobs(
    ctx: WorkerContext,
    *,
    bg_runner: BgRunner | None = None,
    max_jobs: int = 10,
    now: datetime | None = None,
) -> int:
    """Claim and run due jobs from ``sd_worker_jobs``."""
    jobs_coll = ctx.mdb[WORKER_JOBS_COLLECTION]
    processed = 0
    check_leadership()
    await _recover_interrupted_jobs(ctx, now or dt_now())

    for _ in range(max_jobs):
        check_leadership()
        current_now = now or dt_now()
        job = await jobs_coll.find_one_and_update(
            {"state": "pending", "runAt": {"$lte": current_now}},
            {
                "$set": {
                    "state": "running",
                    "startedAt": current_now,
                    "error": None,
                },
                "$inc": {"attempts": 1},
            },
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if job is None:
            break

        processed += 1
        job_id = str(job["_id"])
        job_type = str(job.get("jobType", ""))
        attempts = int(job.get("attempts") or 1)
        bg_job_id = str(job.get("bgJobId") or job_id)
        raw_oid = job.get("oid")
        oid_str = str(raw_oid) if raw_oid is not None else None
        err_msg: str | None = None
        exit_code = int(BgJobExitCode.SUCCESS)

        try:
            check_leadership()
            if job_type in STANDARD_BG_JOB_TYPES:
                runner = bg_runner
                if runner is None:
                    main_bg_mod = importlib.import_module("btrixcloud.main_bg")
                    runner = getattr(main_bg_mod, "run_bg_job")
                ops = _build_ops_tuple(ctx)
                exit_code = int(
                    await runner(
                        job_type,
                        ops=ops,
                        oid=oid_str,
                        crawl_type=job.get("crawlType"),
                        crawl_id=job.get("crawlId"),
                        coll_id=job.get("collId"),
                    )
                )
            elif job_type == BgJobType.DELETE_REPLICA.value:
                await _run_delete_replica(ctx, job)
            elif job_type == BgJobType.DELETE_ORG_FILES.value:
                await _run_delete_org_files(ctx, job)
            elif job_type == BgJobType.COPY_REPLICAS.value:
                await _run_copy_replicas(ctx, job)
            else:
                exit_code = int(BgJobExitCode.FATAL_DONT_RETRY)
                err_msg = f"unsupported_job_type:{job_type}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            exit_code = int(BgJobExitCode.ERROR)
            err_msg = f"{type(exc).__name__}: {exc}"[:ERROR_TEXT_LIMIT]
            logger.exception(
                "docker_worker_job_exception",
                job_id=job_id,
                job_type=job_type,
                attempts=attempts,
            )

        finish_dt = now or dt_now()
        if exit_code == BgJobExitCode.SUCCESS:
            await jobs_coll.update_one(
                {"_id": job["_id"], "state": "running", "attempts": attempts},
                {
                    "$set": {
                        "state": "done",
                        "finishedAt": finish_dt,
                        "error": None,
                    }
                },
            )
            await _finalize_bg_job_record(
                ctx,
                job_id=bg_job_id,
                job_type=job_type,
                success=True,
                started=job.get("startedAt") or current_now,
                finished=finish_dt,
                oid=oid_str,
            )
        elif (
            exit_code == BgJobExitCode.FATAL_DONT_RETRY or attempts >= MAX_JOB_ATTEMPTS
        ):
            final_err = (err_msg or f"exit_code:{exit_code}")[:ERROR_TEXT_LIMIT]
            await jobs_coll.update_one(
                {"_id": job["_id"], "state": "running", "attempts": attempts},
                {
                    "$set": {
                        "state": "failed",
                        "finishedAt": finish_dt,
                        "error": final_err,
                    }
                },
            )
            await _finalize_bg_job_record(
                ctx,
                job_id=bg_job_id,
                job_type=job_type,
                success=False,
                started=job.get("startedAt") or current_now,
                finished=finish_dt,
                oid=oid_str,
            )
        else:
            backoff = timedelta(
                seconds=BASE_RETRY_BACKOFF_SECONDS * (2 ** (attempts - 1))
            )
            retry_err = (err_msg or f"exit_code:{exit_code}")[:ERROR_TEXT_LIMIT]
            await jobs_coll.update_one(
                {"_id": job["_id"], "state": "running", "attempts": attempts},
                {
                    "$set": {
                        "state": "pending",
                        "runAt": finish_dt + backoff,
                        "startedAt": None,
                        "finishedAt": None,
                        "error": retry_err,
                    }
                },
            )

    return processed


async def evaluate_worker_schedules(
    ctx: WorkerContext, *, now: datetime | None = None
) -> int:
    """Evaluate ``sd_worker_schedules`` and enqueue due ``sd_worker_jobs``."""
    current_now = now or dt_now()
    now_utc = _utc(current_now)
    schedules_coll = ctx.mdb[WORKER_SCHEDULES_COLLECTION]
    jobs_coll = ctx.mdb[WORKER_JOBS_COLLECTION]
    triggered = 0

    async for sched in schedules_coll.find({}):
        check_leadership()
        sched_id = sched["_id"]
        cron_expr = str(sched.get("cronExpr") or "")
        job_type = str(sched.get("jobType") or "")
        if not cron_expr or not job_type:
            continue

        try:
            fire = last_fire(cron_expr, now_utc)
        except CronError as exc:
            logger.warning(
                "docker_worker_schedule_invalid_cron",
                schedule_id=str(sched_id),
                cron_expr=cron_expr,
                error=str(exc),
            )
            continue

        last_fire_at = sched.get("lastFireAt")
        is_first_run = last_fire_at is None
        if not is_first_run:
            last_fire_utc = _utc(last_fire_at)
            if fire <= last_fire_utc:
                continue
            if (now_utc - fire) > WORKER_SCHEDULE_CATCHUP_WINDOW:
                continue

        check_leadership()
        claimed = await schedules_coll.find_one_and_update(
            {"_id": sched_id, "lastFireAt": last_fire_at},
            {"$set": {"lastFireAt": fire}},
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if claimed is None:
            continue

        job_id = f"{sched_id}-{fire.strftime('%Y%m%dT%H%MZ')}"
        try:
            await jobs_coll.insert_one(
                {
                    "_id": job_id,
                    "jobType": job_type,
                    "bgJobId": job_id,
                    "state": "pending",
                    "attempts": 0,
                    "runAt": now_utc,
                    "createdAt": now_utc,
                    "startedAt": None,
                    "finishedAt": None,
                    "error": None,
                }
            )
            triggered += 1
        except pymongo.errors.DuplicateKeyError:
            pass

    return triggered


def _parse_crawl_config(doc: dict[str, Any]) -> Any:
    try:
        return CrawlConfig.from_dict(doc)
    except ValidationError:
        cid = doc.get("_id") or doc.get("id")
        return SimpleNamespace(
            id=cid,
            oid=doc.get("oid"),
            schedule=doc.get("schedule", ""),
            modifiedBy=doc.get("modifiedBy"),
            proxyId=doc.get("proxyId"),
            profileid=doc.get("profileid"),
            browserWindows=doc.get("browserWindows", 1),
            dedupeCollId=doc.get("dedupeCollId"),
        )


# pylint: disable=too-many-locals,too-many-branches
async def run_docker_workflow_crons(
    ctx: WorkerContext, *, now: datetime | None = None
) -> int:
    """Evaluate scheduled workflows in ``crawl_configs`` and enqueue crawl tasks."""
    current_now = now or dt_now()
    now_utc = _utc(current_now)

    crawl_config_ops = (
        getattr(ctx, "crawl_config_ops", None)
        or getattr(ctx.crawl_ops, "crawl_configs", None)
        or getattr(ctx.org_ops, "crawl_config_ops", None)
    )
    user_ops = (
        ctx.user_manager
        or getattr(ctx.org_ops, "user_manager", None)
        or getattr(crawl_config_ops, "user_manager", None)
    )
    audit = getattr(getattr(ctx.storage_ops, "registry", None), "audit", None)
    task_queue = TaskQueue(ctx.mdb, audit)

    triggered = 0
    cursor = ctx.mdb["crawl_configs"].find(
        {
            "inactive": {"$ne": True},
            "schedule": {"$nin": [None, ""]},
        }
    )

    async for doc in cursor:
        check_leadership()
        cid = doc.get("_id") or doc.get("id")
        schedule = doc.get("schedule")
        if not isinstance(schedule, str) or not schedule.strip():
            continue

        try:
            fire_dt = last_fire(schedule, now_utc)
        except CronError:
            logger.warning(
                "docker_cron_invalid_schedule",
                cid=str(cid),
                schedule=schedule,
            )
            continue

        if (now_utc - fire_dt) > WORKFLOW_CRON_WINDOW:
            continue

        lock_id = f"cron:{cid}:{fire_dt.strftime('%Y%m%dT%H%MZ')}"
        check_leadership()
        try:
            await ctx.mdb[LOCKS_COLLECTION].insert_one(
                {
                    "_id": lock_id,
                    "cid": cid,
                    "fireAt": fire_dt,
                    "createdAt": now_utc,
                    "expiresAt": now_utc + timedelta(hours=1),
                }
            )
        except pymongo.errors.DuplicateKeyError:
            continue

        try:
            crawlconfig = _parse_crawl_config(doc)
            oid = crawlconfig.oid
            org = None
            try:
                org = await ctx.org_ops.get_org_by_id(oid)
            except Exception:  # pylint: disable=broad-exception-caught
                org = None
            if org is None:
                logger.error("docker_cron_org_not_found", cid=str(cid), oid=str(oid))
                continue

            if getattr(org, "readOnly", False):
                logger.warning(
                    "docker_cron_org_readonly",
                    cid=str(cid),
                    oid=str(oid),
                )
                continue

            userid = getattr(crawlconfig, "modifiedBy", None)
            user = (
                await user_ops.get_by_id(userid)
                if userid is not None and user_ops is not None
                else None
            )
            if not userid or not user:
                logger.error(
                    "docker_cron_user_not_found",
                    cid=str(cid),
                    oid=str(oid),
                    user_id=str(userid) if userid else None,
                )
                continue

            if (
                crawlconfig.proxyId
                and crawl_config_ops is not None
                and hasattr(crawl_config_ops, "get_crawler_proxy")
                and not crawl_config_ops.get_crawler_proxy(crawlconfig.proxyId)
            ):
                logger.warning(
                    "docker_cron_proxy_missing",
                    cid=str(cid),
                    oid=str(oid),
                    proxy_id=crawlconfig.proxyId,
                )
                continue

            if (
                crawlconfig.profileid
                and crawl_config_ops is not None
                and hasattr(crawl_config_ops, "profiles")
            ):
                (
                    profile_filename,
                    crawlconfig.proxyId,
                    _,
                ) = await crawl_config_ops.profiles.get_profile_filename_proxy_channel(
                    crawlconfig.profileid, org
                )
                if not profile_filename:
                    logger.error(
                        "docker_cron_profile_not_found",
                        cid=str(cid),
                        oid=str(oid),
                        profileid=str(crawlconfig.profileid),
                    )
                    continue

                profile_storage = await crawl_config_ops.profiles.get_profile_storage(
                    crawlconfig.profileid, org
                )
                registry = getattr(ctx.storage_ops, "registry", None)
                if (
                    profile_storage
                    and not profile_storage.custom
                    and registry is not None
                    and registry.is_loaded()
                ):
                    try:
                        await registry.require_writable(profile_storage.name)
                    except StorageSelectionError as exc:
                        logger.warning(
                            "docker_cron_storage_unavailable",
                            cid=str(cid),
                            oid=str(oid),
                            reason=exc.code,
                        )
                        continue

            if crawl_config_ops is None:
                raise RuntimeError("crawl_config_ops unavailable")

            crawl_id = f"sched-{fire_dt.strftime('%Y%m%d%H%M%S')}-{str(cid)[:12]}"
            check_leadership()
            await crawl_config_ops.add_new_crawl(
                crawl_id,
                crawlconfig,
                user,
                org,
                manual=False,
            )
            await task_queue.enqueue(
                crawl_id=crawl_id,
                oid=oid,
                cid=crawlconfig.id,
                task_type="crawl",
                requirements=TaskRequirements(
                    browserWindows=crawlconfig.browserWindows or 1,
                    needsProfile=bool(crawlconfig.profileid),
                    dedupe=bool(crawlconfig.dedupeCollId),
                    qa=False,
                    proxy=bool(crawlconfig.proxyId),
                ),
            )
            triggered += 1
        except asyncio.CancelledError:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("docker_cron_trigger_failed", cid=str(cid))

    return triggered


def _discard_result(
    action: Callable[[WorkerContext], Awaitable[object]],
) -> Callable[[WorkerContext], Awaitable[None]]:
    async def run(ctx: WorkerContext) -> None:
        await action(ctx)

    return run


def docker_worker_jobs() -> list[PeriodicJob]:
    """Periodic worker jobs active in Docker mode."""
    return [
        PeriodicJob(
            "docker-worker-schedules",
            30,
            _discard_result(evaluate_worker_schedules),
        ),
        PeriodicJob(
            "docker-workflow-crons",
            30,
            _discard_result(run_docker_workflow_crons),
        ),
        PeriodicJob(
            "docker-worker-jobs",
            5,
            _discard_result(process_worker_jobs),
            jitter_seconds=1,
        ),
    ]
