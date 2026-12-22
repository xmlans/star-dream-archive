"""Kubernetes-agnostic crawl lifecycle and finalization helpers.

Shared by ``operator/crawls.py`` (k8s CrawlOperator) and M3's agent executor
so completion stats, file accounting, stopping checks, webhooks, and failure
cleanup behave identically across execution backends.
"""

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

import structlog
from fastapi import HTTPException

from ..models import (
    FAILED_STATES,
    PAUSED_STATES,
    RUNNING_AND_WAITING_STATES,
    SUCCESSFUL_STATES,
    TYPE_ALL_CRAWL_STATES,
    TYPE_NON_RUNNING_STATES,
    CrawlCompleteIn,
    CrawlFile,
    CrawlStats,
    Organization,
    StorageRef,
)
from ..utils import dt_now, run_async_task, str_to_date

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

LifecycleStopReason = Literal[
    "stopped_by_user",
    "paused",
    "stopped_pause_expired",
    "time-limit",
    "size-limit",
    "stopped_storage_quota_reached",
    "stopped_time_quota_reached",
    "stopped_org_readonly",
    "stopped_for_next_scheduled_crawl",
    "paused_storage_quota_reached",
    "paused_time_quota_reached",
    "paused_rate_limit_time_reached",
    "paused_org_readonly",
]


def _coerce_dt(value: datetime | str | None) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        return str_to_date(value)
    return None


# pylint: disable=too-many-arguments
async def add_file_to_crawl(
    crawl_ops: Any,
    storage_ops: Any,
    org_ops: Any,
    *,
    db_crawl_id: str,
    is_qa: bool,
    org: Organization,
    oid: UUID,
    storage: StorageRef,
    filename: str,
    size: int,
    file_hash: str,
) -> int:
    """Persist a completed crawl file and update storage/org usage."""
    rel_filename = storage_ops.get_org_relative_path(org, storage, filename)
    crawl_file = CrawlFile(
        filename=rel_filename,
        size=size,
        hash=file_hash,
        storage=storage,
    )
    await crawl_ops.add_crawl_file(db_crawl_id, is_qa, crawl_file, size)
    await storage_ops.inc_storage_usage(storage, size, 1)

    # Do not count QA WACZs against org storage quota, matching upstream.
    if not is_qa:
        await org_ops.inc_org_bytes_stored(oid, size, "crawl", active_crawl=True)

    return size


# pylint: disable=too-many-arguments
async def add_crawl_complete_in_to_crawl(
    crawl_ops: Any,
    storage_ops: Any,
    org_ops: Any,
    *,
    db_crawl_id: str,
    is_qa: bool,
    org: Organization,
    oid: UUID,
    storage: StorageRef,
    cc_data: dict[str, Any] | CrawlCompleteIn,
) -> int:
    """Validate ``CrawlCompleteIn`` payload and persist the crawl file."""
    filecomplete = (
        cc_data if isinstance(cc_data, CrawlCompleteIn) else CrawlCompleteIn(**cc_data)
    )
    return await add_file_to_crawl(
        crawl_ops,
        storage_ops,
        org_ops,
        db_crawl_id=db_crawl_id,
        is_qa=is_qa,
        org=org,
        oid=oid,
        storage=storage,
        filename=filecomplete.filename,
        size=filecomplete.size,
        file_hash=filecomplete.hash,
    )


# pylint: disable=too-many-arguments,too-many-return-statements,too-many-branches,too-many-locals
async def is_crawl_stopping(
    crawl_ops: Any,
    org_ops: Any,
    *,
    org: Organization,
    oid: UUID,
    stopping: bool = False,
    timeout: int = 0,
    max_crawl_size: int = 0,
    paused_at: datetime | None = None,
    elapsed_crawl_time: int = 0,
    last_updated_time: datetime | str | None = None,
    current_size: int = 0,
    stop_reason: str | None = None,
    rate_limited: bool = False,
    rate_limited_at: datetime | str | None = None,
    rate_limit_duration_delta: timedelta | None = None,
    on_request_pause: Callable[[LifecycleStopReason], LifecycleStopReason | None]
    | None = None,
    now: datetime | None = None,
) -> LifecycleStopReason | None:
    """Evaluate stopping/auto-pause rules identically to CrawlOperator."""
    if stopping:
        return "stopped_by_user"

    current_now = now or dt_now()

    if timeout:
        elapsed = elapsed_crawl_time
        last_updated_dt = _coerce_dt(last_updated_time)
        if last_updated_dt:
            elapsed += int((current_now - last_updated_dt).total_seconds())
        if elapsed > timeout:
            return "time-limit"

    if max_crawl_size and current_size > max_crawl_size:
        return "size-limit"

    if org.readOnly:
        if paused_at:
            return "paused_org_readonly"
        if on_request_pause:
            on_request_pause("paused_org_readonly")
        return None

    if org.quotas.storageQuota:
        active_pending = await crawl_ops.get_active_crawls_pending_size(oid)
        if org_ops.storage_quota_reached(org, active_pending):
            if paused_at:
                return "paused_storage_quota_reached"
            if on_request_pause:
                on_request_pause("paused_storage_quota_reached")
            return None

    if org_ops.exec_mins_quota_reached(org):
        if paused_at:
            return "paused_time_quota_reached"
        if on_request_pause:
            on_request_pause("paused_time_quota_reached")
        return None

    if rate_limited and rate_limited_at and rate_limit_duration_delta:
        rate_limited_dt = _coerce_dt(rate_limited_at)
        if (
            rate_limited_dt
            and (current_now - rate_limited_dt) > rate_limit_duration_delta
        ):
            return "paused_rate_limit_time_reached"

    if paused_at and stop_reason not in PAUSED_STATES:
        return "paused"

    return None


# pylint: disable=too-many-arguments
async def record_first_crawl_start(
    crawl_ops: Any,
    event_webhook_ops: Any,
    *,
    crawl_id: str,
    db_crawl_id: str,
    is_qa: bool,
    oid: UUID,
    qa_source_crawl_id: str | None = None,
    scheduled: bool = False,
    now: datetime | None = None,
) -> datetime:
    """Record initial execution timestamp and trigger start webhook."""
    current_now = now or dt_now()
    logger.info(
        "crawl_first_started",
        now=current_now,
        crawl_id=crawl_id,
        unstructured_message=(
            f"Crawl first started, webhooks called {current_now} {crawl_id}"
        ),
    )
    if not qa_source_crawl_id:
        run_async_task(
            event_webhook_ops.create_crawl_started_notification(
                crawl_id, oid, scheduled=scheduled
            )
        )
    else:
        run_async_task(
            event_webhook_ops.create_qa_analysis_started_notification(
                crawl_id, oid, qa_source_crawl_id
            )
        )

    await crawl_ops.inc_crawl_exec_time(db_crawl_id, is_qa, 0, current_now)
    return current_now


# pylint: disable=too-many-arguments
async def increment_crawl_exec_time(
    crawl_ops: Any,
    org_ops: Any,
    *,
    db_crawl_id: str,
    is_qa: bool,
    oid: UUID,
    exec_time: int,
    now: datetime | None = None,
) -> datetime:
    """Persist incremental execution time to org stats and crawl document."""
    current_now = now or dt_now()
    if exec_time:
        await org_ops.inc_org_time_stats(oid, exec_time, True, is_qa)

    await crawl_ops.inc_crawl_exec_time(db_crawl_id, is_qa, exec_time, current_now)
    return current_now


async def inc_crawl_complete_stats(
    org_ops: Any,
    *,
    crawl_id: str,
    oid: UUID,
    started: datetime | str | None,
    finished: datetime,
    is_qa: bool = False,
    completion_id: UUID | None = None,
) -> int:
    """Increment total crawl duration stats on org when a crawl succeeds."""
    started_dt = _coerce_dt(started)
    if not started_dt:
        logger.error(
            "crawl_start_time_missing",
            crawl_id=crawl_id,
            finished=finished,
            unstructured_message=(
                "Missing crawl start time, unable to increment crawl stats"
            ),
        )
        return 0

    duration = int((finished - started_dt).total_seconds())
    logger.debug(
        "crawl_duration_computed",
        started=started_dt,
        finished=finished,
        duration=duration,
        crawl_id=crawl_id,
        unstructured_message=f"Duration: {duration}",
    )
    if completion_id is None:
        await org_ops.inc_org_time_stats(oid, duration, False, is_qa)
    else:
        await org_ops.inc_org_time_stats(
            oid,
            duration,
            False,
            is_qa,
            completion_id=completion_id,
            completed_at=finished,
        )
    return duration


# pylint: disable=too-many-arguments
async def mark_finished(
    crawl_ops: Any,
    org_ops: Any,
    *,
    crawl_id: str,
    db_crawl_id: str,
    is_qa: bool,
    oid: UUID,
    state: TYPE_NON_RUNNING_STATES,
    started: datetime | str | None = None,
    stats: CrawlStats | None = None,
    allowed_from: Sequence[TYPE_ALL_CRAWL_STATES] = RUNNING_AND_WAITING_STATES,
    finished: datetime | None = None,
) -> tuple[bool, datetime]:
    """Transition crawl DB record to terminal state and record duration stats."""
    finished_dt = finished or dt_now()
    updated = await crawl_ops.update_crawl_state_if_allowed(
        db_crawl_id,
        is_qa,
        state=state,
        allowed_from=allowed_from,
        finished=finished_dt,
        stats=stats,
    )
    if not updated:
        return False, finished_dt

    if state in SUCCESSFUL_STATES:
        await inc_crawl_complete_stats(
            org_ops,
            crawl_id=crawl_id,
            oid=oid,
            started=started,
            finished=finished_dt,
            is_qa=is_qa,
        )

    return True, finished_dt


# pylint: disable=too-many-arguments
async def fail_crawl(
    crawl_ops: Any,
    org_ops: Any,
    *,
    crawl_id: str,
    db_crawl_id: str,
    is_qa: bool,
    oid: UUID,
    started: datetime | str | None = None,
    stats: CrawlStats | None = None,
    fail_reason: str | None = None,
    allowed_from: Sequence[TYPE_ALL_CRAWL_STATES] = RUNNING_AND_WAITING_STATES,
    finished: datetime | None = None,
) -> tuple[bool, Literal["failed", "failed_not_logged_in"], datetime]:
    """Mark a crawl as failed (or ``failed_not_logged_in``)."""
    failed_state: Literal["failed", "failed_not_logged_in"] = (
        "failed_not_logged_in" if fail_reason == "not_logged_in" else "failed"
    )
    updated, finished_dt = await mark_finished(
        crawl_ops,
        org_ops,
        crawl_id=crawl_id,
        db_crawl_id=db_crawl_id,
        is_qa=is_qa,
        oid=oid,
        state=failed_state,
        started=started,
        stats=stats,
        allowed_from=allowed_from,
        finished=finished,
    )
    return updated, failed_state, finished_dt


# pylint: disable=too-many-arguments,too-many-locals
async def do_crawl_finished_tasks(
    crawl_ops: Any,
    crawl_config_ops: Any,
    page_ops: Any,
    org_ops: Any,
    coll_ops: Any,
    event_webhook_ops: Any,
    *,
    crawl_id: str,
    db_crawl_id: str,
    cid: UUID,
    oid: UUID,
    state: TYPE_NON_RUNNING_STATES,
    files_added_size: int = 0,
    profileid: str | UUID | None = None,
    profile_update: str | None = None,
    req_crawls: list[str] | None = None,
    dedupe_coll_id: str | UUID | None = None,
    on_dedupe_finish: Callable[[bool], Awaitable[None]] | None = None,
    on_cleanup: Callable[[], Awaitable[None]] | None = None,
    completion_id: UUID | None = None,
) -> None:
    """Run post-completion stats, cleanup, collection linking, and webhooks."""
    try:
        db_crawl = await crawl_ops.get_crawl_raw(db_crawl_id)
    except HTTPException as exc:
        if completion_id is not None and exc.status_code != 404:
            raise
        db_crawl = None

    if not db_crawl or db_crawl.get("deleted") or db_crawl.get("deleting"):
        if on_cleanup:
            await on_cleanup()
        return

    once = {"completion_id": completion_id} if completion_id else {}
    if state in SUCCESSFUL_STATES:
        if dedupe_coll_id and on_dedupe_finish:
            await on_dedupe_finish(True)

        await crawl_config_ops.stats_recompute_last(cid, files_added_size, 1, 1, **once)
        await page_ops.set_archived_item_page_counts(crawl_id)
        await org_ops.set_last_crawl_finished(oid)
        await org_ops.update_org_bytes_stored_finished_crawl(crawl_id, oid, **once)
        await coll_ops.add_successful_crawl_to_collections(crawl_id, cid, oid)

        if profile_update and profileid:
            await crawl_config_ops.profiles.update_profile_from_crawl_upload(
                oid,
                UUID(str(profileid)),
                cid,
                crawl_id,
                profile_update,
            )

        if req_crawls:
            await crawl_ops.link_required_crawls(oid, crawl_id, req_crawls)
    else:
        await crawl_config_ops.stats_recompute_last(cid, 0, 1, 0, **once)
        # Agent finalization has already detached the files and queued their
        # deletion with an idempotent accounting reservation.
        if completion_id is None:
            await crawl_ops.delete_failed_crawl_files(crawl_id, oid)
        await page_ops.delete_crawl_pages(crawl_id, oid)

        if dedupe_coll_id and on_dedupe_finish:
            await on_dedupe_finish(False)

    await event_webhook_ops.create_crawl_finished_notification(
        crawl_id, oid, state, **once
    )

    if on_cleanup:
        await on_cleanup()


async def do_qa_run_finished_tasks(
    page_ops: Any,
    *,
    db_crawl_id: str,
    qa_run_id: str,
    state: TYPE_NON_RUNNING_STATES,
    on_cleanup: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Run post-completion cleanup for QA runs."""
    if state in FAILED_STATES:
        await page_ops.delete_qa_run_from_pages(db_crawl_id, qa_run_id)

    if on_cleanup:
        await on_cleanup()
