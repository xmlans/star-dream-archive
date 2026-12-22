"""Agent protocol API (``/api/agent/*``) and superuser node API (``/api/sd/nodes*``)."""

# pylint: disable=too-many-lines

import json
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import structlog
import pymongo
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AliasChoices, BaseModel, Field, model_validator

from ..models import (
    PAUSED_STATES,
    RUNNING_AND_WAITING_STATES,
    SUCCESSFUL_STATES,
    TYPE_NON_RUNNING_STATES,
    CrawlStats,
    Page,
    SuccessResponse,
    User,
)
from ..utils import default_origin, dt_now, is_bool, str_to_date
from . import crawl_lifecycle, dedupe
from .agent_finish import AgentFinalizer, Finish
from .executors.agent import AgentExecutor
from .nodes import (
    NodeCreateIn,
    NodeCreateOut,
    NodeDoc,
    NodeOut,
    NodeRegisterIn,
    NodeRegisterOut,
    NodeReported,
    NodesStore,
    NodeStoreError,
    NodeUpdateIn,
)
from .scheduler import get_scheduler_settings
from .settings import SchedulerSettings, SettingsStore
from .storage_ops_models import StorageOpIn, StorageOpType
from .storage_ops_service import StorageOpsService
from .storage_registry import StorageRegistryError
from .storage_verify import FileCheckKind
from .task_queue import (
    ACTIVE_TASK_STATES,
    MAX_HISTORY_ENTRIES,
    TERMINAL_TASK_STATES,
    CrawlTaskDoc,
    TaskDesired,
    TaskHistoryEntry,
    TaskQueue,
)
from .upload_sessions import UploadSessionError, UploadSessionOut, UploadSessionStore

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)
_REPORTING_STATES = ("running", "pausing", "paused", "stopping")
_ALLOWED_PROGRESS_STATES = frozenset(
    {
        "running",
        "generate-wacz",
        "uploading-wacz",
        "pending-wait",
        "rate-limited",
        "paused",
    }
)


class HeartbeatTaskItem(BaseModel):
    """One running/assigned task reported by an agent heartbeat."""

    taskId: str
    leaseId: str | None = None
    state: str | None = None


class HeartbeatIn(BaseModel):
    """POST /api/agent/heartbeat."""

    reported: NodeReported = Field(default_factory=NodeReported)
    runningTasks: list[HeartbeatTaskItem | str] = Field(default_factory=list)


class HeartbeatOut(BaseModel):
    """POST /api/agent/heartbeat response."""

    assign: list[dict[str, Any]] = Field(default_factory=list)
    commands: dict[str, Literal["pause", "resume", "stop", "cancel"]] = Field(
        default_factory=dict
    )
    revoke: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)


class _LeaseSeqIn(BaseModel):
    taskId: UUID | None = None
    leaseId: UUID
    seq: int = Field(ge=1)


class TaskAckIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/ack."""


class TaskProgressStats(BaseModel):
    """Progress counters reported by the agent."""

    found: int = Field(default=0, ge=0)
    done: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    size: int = Field(default=0, ge=0)
    pendingSize: int | None = Field(default=None, ge=0)
    rateLimited: bool = False
    profileUpdate: str | None = None
    reqCrawls: list[str] = Field(default_factory=list)


class TaskProgressIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/progress."""

    state: str | None = None
    stats: TaskProgressStats | None = None
    execSeconds: int = Field(default=0, ge=0)
    pages: list[dict[str, Any]] = Field(default_factory=list)
    logs: list[str | dict[str, Any]] = Field(default_factory=list)


class TaskUploadCreateIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/uploads."""

    key: str = Field(min_length=1, max_length=512)
    multipart: bool = False


class TaskUploadPartsIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/uploads/{sid}/parts."""

    partNumbers: list[int] = Field(min_length=1, max_length=1000)


class CompletePartIn(BaseModel):
    """Supports either ``{n, etag}`` (design 4.3) or ``{partNumber, etag}``."""

    partNumber: int = Field(
        validation_alias=AliasChoices("partNumber", "n"), ge=1, le=10000
    )
    etag: str = Field(min_length=1)

    def to_part_dict(self) -> dict[str, Any]:
        """Convert to normalized dict for ``complete_multipart``."""
        return self.model_dump()


class TaskUploadCompleteIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/uploads/{sid}/complete."""

    parts: list[CompletePartIn] = Field(min_length=1, max_length=10000)

    @model_validator(mode="after")
    def distinct_parts(self):
        """Reject invalid part lists before consuming a report sequence."""
        if len({part.partNumber for part in self.parts}) != len(self.parts):
            raise ValueError("duplicate part number")
        return self


class TaskFileIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/files."""

    key: str = Field(min_length=1, max_length=512)
    size: int = Field(ge=0)
    hash: str = Field(min_length=1, max_length=128)


class TaskDownloadIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/downloads."""

    key: str = Field(min_length=1, max_length=512)


class TaskDedupeIn(BaseModel):
    """POST /api/agent/tasks/{task_id}/dedupe. Read-only, so without a sequence."""

    leaseId: UUID
    hashes: list[Annotated[str, Field(pattern=dedupe.HASH_PATTERN)]] = Field(
        min_length=1, max_length=dedupe.MAX_LOOKUP
    )


class TaskFinishedIn(_LeaseSeqIn):
    """POST /api/agent/tasks/{task_id}/finished."""

    exitCode: int = 0
    reason: str | None = None
    finalStats: TaskProgressStats | None = None


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _build_crawl_stats(stats_in: TaskProgressStats) -> CrawlStats:
    return CrawlStats(
        found=stats_in.found,
        done=stats_in.done,
        size=stats_in.size,
        req_crawls=list(stats_in.reqCrawls),
    )


def _has_active_lease(
    task: CrawlTaskDoc | None,
    node_id: str,
    lease_id: UUID,
    now: datetime,
) -> bool:
    if task is None or task.executor != "agent" or task.nodeId != node_id:
        return False
    if task.lease is None or task.lease.id != lease_id:
        return False
    return task.state not in TERMINAL_TASK_STATES and task.lease.expiresAt > now


def _desired_command(
    task: CrawlTaskDoc,
) -> Literal["pause", "resume", "stop", "cancel"] | None:
    if task.desired.cancel:
        return "cancel"
    if task.desired.stop:
        return "stop"
    if task.desired.pause and task.state != "paused":
        return "pause"
    if not task.desired.pause and task.state in ("pausing", "paused"):
        return "resume"
    return None


async def _insert_page_fallback(
    task_queue: TaskQueue,
    page_dict: dict[str, Any],
    db_crawl_id: str,
    oid: UUID,
    now: datetime,
) -> None:
    raw_id = page_dict.get("id")
    try:
        page_id = UUID(str(raw_id)) if raw_id else uuid4()
    except (TypeError, ValueError):
        page_id = uuid4()
    status = page_dict.get("status")
    if not status and page_dict.get("loadState"):
        status = 200
    ts = page_dict.get("ts")
    page = Page(
        id=page_id,
        oid=oid,
        crawl_id=db_crawl_id,
        url=page_dict.get("url", ""),
        title=page_dict.get("title"),
        loadState=page_dict.get("loadState"),
        status=status,
        mime=page_dict.get("mime", "text/html"),
        filename=page_dict.get("filename"),
        depth=page_dict.get("depth"),
        isSeed=page_dict.get("isSeed") or page_dict.get("seed", False),
        favIconUrl=page_dict.get("favIconUrl"),
        ts=str_to_date(ts) if isinstance(ts, str) and ts else (ts or now),
    )
    page.compute_page_type()
    try:
        await task_queue.mdb["pages"].insert_one(
            page.to_dict(exclude_unset=True, exclude_none=True)
        )
    except pymongo.errors.DuplicateKeyError:
        pass


# pylint: disable=too-many-arguments
async def _ingest_pages_and_logs(
    task_queue: TaskQueue,
    task: CrawlTaskDoc,
    data: TaskProgressIn,
    *,
    page_ops: Any,
    crawl_log_ops: Any,
    now: datetime,
) -> None:
    db_crawl_id = task.qaSourceCrawlId or task.crawlId
    qa_run_id = task.crawlId if task.type == "qa" else None

    for page_dict in data.pages:
        if page_ops is not None:
            await page_ops.add_page_to_db(page_dict, db_crawl_id, qa_run_id, task.oid)
        else:
            await _insert_page_fallback(
                task_queue, page_dict, db_crawl_id, task.oid, now
            )

    for log_entry in data.logs:
        log_line = json.dumps(log_entry) if isinstance(log_entry, dict) else log_entry
        if crawl_log_ops is not None:
            await crawl_log_ops.add_log_line(
                db_crawl_id, task.oid, log_line=log_line, qa_run_id=qa_run_id
            )
            continue
        try:
            parsed = json.loads(log_line)
        except ValueError:
            parsed = {
                "timestamp": now,
                "logLevel": "info",
                "context": "agent",
                "message": log_line,
            }
        await task_queue.mdb["crawl_logs"].insert_one(
            {
                "_id": uuid4(),
                "crawlId": db_crawl_id,
                "oid": task.oid,
                "qaRunId": qa_run_id,
                "timestamp": parsed.get("timestamp", now),
                "logLevel": parsed.get("logLevel", "info"),
                "context": parsed.get("context", "agent"),
                "message": parsed.get("message", ""),
                "details": parsed.get("details"),
            }
        )


async def _apply_progress_state(
    task_queue: TaskQueue,
    task: CrawlTaskDoc,
    data: TaskProgressIn,
    *,
    db_crawl_id: str,
    now: datetime,
) -> None:
    if not data.state or data.state not in _ALLOWED_PROGRESS_STATES:
        return
    # Only the accepted generation and progress sequence may update the crawl.
    assert task.lease is not None
    if not await task_queue.coll.find_one(
        {
            "_id": task.id,
            "state": task.state,
            "lastSeq": task.lastSeq,
            "lease.id": task.lease.id,
            "lease.expiresAt": {"$gt": now},
        },
        {"_id": 1},
    ):
        return
    if task.state not in ("pausing", "stopping"):
        await task_queue.mdb["crawls"].update_one(
            {"_id": db_crawl_id, "state": {"$in": list(RUNNING_AND_WAITING_STATES)}},
            {"$set": {"state": data.state}},
        )


# pylint: disable=too-many-arguments
async def _evaluate_progress_stopping(
    task_queue: TaskQueue,
    task: CrawlTaskDoc,
    data: TaskProgressIn,
    *,
    crawl_ops: Any,
    org_ops: Any,
    now: datetime,
) -> TaskDesired:
    desired = TaskDesired(**task.desired.model_dump())
    if (
        crawl_ops is None
        or org_ops is None
        or task.lease is None
        or task.state == "stopping"
    ):
        return desired
    db_crawl_id = task.qaSourceCrawlId or task.crawlId
    crawl_doc = await task_queue.mdb["crawls"].find_one({"_id": db_crawl_id})
    if not crawl_doc:
        return desired

    org = await org_ops.get_org_by_id(task.oid)
    pause_requests: list[str] = []
    current_size = (
        data.stats.size
        if data.stats is not None
        else int(crawl_doc.get("stats", {}).get("size", 0))
    )
    stop_reason = await crawl_lifecycle.is_crawl_stopping(
        crawl_ops,
        org_ops,
        org=org,
        oid=task.oid,
        stopping=bool(crawl_doc.get("stopping")),
        timeout=int(crawl_doc.get("crawlTimeout") or 0),
        max_crawl_size=int(crawl_doc.get("maxCrawlSize") or 0),
        paused_at=crawl_doc.get("pausedAt"),
        elapsed_crawl_time=int(crawl_doc.get("crawlExecSeconds") or 0),
        last_updated_time=crawl_doc.get("_lut"),
        current_size=current_size,
        stop_reason=crawl_doc.get("state"),
        rate_limited=bool(data.stats and data.stats.rateLimited),
        rate_limited_at=crawl_doc.get("rateLimitedAt"),
        on_request_pause=pause_requests.append,
        now=now,
    )
    if stop_reason in PAUSED_STATES or pause_requests:
        if task.state == "paused" or task.desired.stop or task.desired.cancel:
            return desired
        desired.pause = True
        changed = await task_queue.coll.update_one(
            {
                "_id": task.id,
                "state": task.state,
                "lease.id": task.lease.id,
                "lastSeq": task.lastSeq,
            },
            {"$set": {"desired.pause": True, "state": "pausing"}},
        )
        if not changed.matched_count:
            return task.desired
        await task_queue.mdb["crawls"].update_one(
            {"_id": db_crawl_id, "pausedAt": None},
            {"$set": {"shouldPause": True, "pausedAt": now}},
        )
    elif stop_reason is not None:
        desired.stop = True
        changed = await task_queue.coll.update_one(
            {
                "_id": task.id,
                "state": task.state,
                "lease.id": task.lease.id,
                "lastSeq": task.lastSeq,
            },
            {"$set": {"desired.stop": True, "state": "stopping"}},
        )
        if not changed.matched_count:
            return task.desired
        await task_queue.mdb["crawls"].update_one(
            {"_id": db_crawl_id},
            {"$set": {"stopping": True}},
        )
    return desired


# pylint: disable=too-many-arguments,too-many-locals,too-many-statements
def init_sd_agent_api(
    app: APIRouter,
    nodes_store: NodesStore,
    task_queue: TaskQueue,
    upload_sessions: UploadSessionStore,
    agent_executor: AgentExecutor,
    settings_store: SettingsStore,
    user_dep: Callable[..., AsyncGenerator[User, None]],
    *,
    crawl_ops: Any = None,
    org_ops: Any = None,
    crawl_config_ops: Any = None,
    page_ops: Any = None,
    coll_ops: Any = None,
    crawl_log_ops: Any = None,
    event_webhook_ops: Any = None,
    storage_ops: Any = None,
    profile_ops: Any = None,
    on_file_accepted: Callable[[CrawlTaskDoc, str], Awaitable[None]] | None = None,
    clock: Callable[[], datetime] = dt_now,
) -> None:
    """Mount ``/api/agent/*`` and ``/api/sd/nodes*`` onto ``app``."""

    async def superuser(user: User = Depends(user_dep)) -> User:
        if not user.is_superuser:
            raise HTTPException(status_code=403, detail="not_allowed")
        return user

    async def require_https(request: Request) -> None:
        if is_bool(os.environ.get("SD_AGENT_ALLOW_INSECURE")):
            return
        system = await settings_store.get_system()
        if not system.security.requireHttpsForAgents:
            return
        # The ASGI server handles proxy headers from configured trusted proxies.
        if request.url.scheme != "https":
            raise HTTPException(status_code=403, detail="https_required")

    async def require_node(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
        _: None = Depends(require_https),
    ) -> NodeDoc:
        token = creds.credentials if creds and creds.scheme.lower() == "bearer" else ""
        if not token:
            auth_header = request.headers.get("authorization", "")
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()
        node = await nodes_store.authenticate_token(token)
        if node is None:
            raise HTTPException(
                status_code=401,
                detail="invalid_node_token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return node

    async def validate_lease_and_seq(
        task_id: UUID,
        node: NodeDoc,
        payload: _LeaseSeqIn,
    ) -> tuple[CrawlTaskDoc, bool]:
        if payload.taskId is not None and payload.taskId != task_id:
            raise HTTPException(status_code=400, detail="task_id_mismatch")

        sched = await get_scheduler_settings(settings_store)
        task = await task_queue.get_task(task_id)
        now = clock()
        if not _has_active_lease(task, node.id, payload.leaseId, now):
            raise HTTPException(status_code=409, detail="lease_revoked")
        assert task is not None
        if payload.seq <= task.lastSeq:
            return task, True

        query: dict[str, Any] = {
            "_id": task_id,
            "executor": "agent",
            "nodeId": node.id,
            "lease.id": payload.leaseId,
            "lease.expiresAt": {"$gt": now},
            "state": task.state,
            "lastSeq": task.lastSeq,
        }
        changes: dict[str, Any] = {"lastSeq": payload.seq}
        update: dict[str, Any] = {
            "$set": changes,
            "$max": {"lease.expiresAt": now + timedelta(seconds=sched.leaseSeconds)},
        }
        if isinstance(payload, TaskAckIn):
            query.update({"state": "assigned", "lease.ackDeadline": {"$gt": now}})
            changes.update(state="running", startedAt=now)
            entry = TaskHistoryEntry(
                at=now, state="running", reason="acked"
            ).model_dump()
            update["$push"] = {
                "history": {"$each": [entry], "$slice": -MAX_HISTORY_ENTRIES}
            }
        elif task.state not in _REPORTING_STATES or task.startedAt is None:
            raise HTTPException(status_code=409, detail="lease_revoked")
        elif isinstance(payload, TaskFinishedIn):
            # The final sequence belongs to the atomic finishing/requeue
            # transition. A crash before that write must leave it reusable.
            return task, False
        elif isinstance(payload, TaskProgressIn):
            changes["lastProgressAt"] = now
            if payload.state == "paused" and task.state != "stopping":
                changes["state"] = "paused"
            elif payload.state == "running" and (
                task.state == "paused"
                or (task.state == "pausing" and not task.desired.pause)
            ):
                changes["state"] = "running"
        doc = await task_queue.coll.find_one_and_update(
            query,
            update,
            return_document=pymongo.ReturnDocument.AFTER,
        )
        if doc is None:
            recheck = await task_queue.get_task(task_id)
            if (
                _has_active_lease(recheck, node.id, payload.leaseId, now)
                and recheck is not None
                and recheck.lastSeq >= payload.seq
            ):
                return recheck, True
            raise HTTPException(status_code=409, detail="lease_revoked")

        return CrawlTaskDoc.from_doc(doc), False

    async def _resolve_task_config_meta(
        task: CrawlTaskDoc,
    ) -> tuple[str | None, int, str | None, str | None]:
        store_filename: str | None = None
        max_crawl_size = 0
        profile_key: str | None = None
        profile_storage_id: str | None = None

        if crawl_config_ops is not None and task.cid is not None:
            try:
                cc = await crawl_config_ops.get_crawl_config(task.cid, task.oid)
                store_filename = getattr(cc, "crawlFilenameTemplate", None) or getattr(
                    crawl_config_ops, "default_filename_template", None
                )
                max_crawl_size = int(getattr(cc, "maxCrawlSize", 0) or 0)
                if getattr(cc, "profileid", None) and org_ops is not None:
                    prof_ops = profile_ops or getattr(
                        crawl_config_ops, "profiles", None
                    )
                    if prof_ops is not None:
                        org = await org_ops.get_org_by_id(task.oid)
                        profile = await prof_ops.get_profile(cc.profileid, org)
                        if profile and profile.resource:
                            profile_key = profile.resource.filename
                            profile_storage_id = profile.resource.storage.name
            except HTTPException:
                pass
        if task.lease and task.lease.storeFilename:
            store_filename = task.lease.storeFilename
        return store_filename, max_crawl_size, profile_key, profile_storage_id

    finalizer = AgentFinalizer(
        task_queue,
        crawl_ops,
        org_ops,
        crawl_config_ops,
        page_ops,
        coll_ops,
        event_webhook_ops,
    )

    async def reject_assignment(task: CrawlTaskDoc, sched: SchedulerSettings) -> None:
        """Count an assignment that cannot be delivered as a failed attempt."""
        assert task.lease is not None
        now = clock()
        max_attempts = task.maxAttempts if task.maxAttempts != 3 else sched.maxAttempts
        if task.attempt < max_attempts:
            await AgentExecutor.requeue_task_with_backoff(
                task_queue,
                task,
                retry_backoff_seconds=sched.retryBackoffSeconds,
                reason="task_spec_failed",
                now=now,
            )
            return
        # The worker completes staged results, away from the heartbeat.
        await finalizer.stage(
            task,
            Finish(leaseId=task.lease.id, state="failed", at=now),
            reason="task_spec_failed",
        )

    # ------------------------------------------------------------------
    # Agent routes (/api/agent/*)
    # ------------------------------------------------------------------
    agent_router = APIRouter(prefix="/agent", tags=["agent"])

    @agent_router.post(
        "/register",
        response_model=NodeRegisterOut,
        dependencies=[Depends(require_https)],
    )
    async def agent_register(data: NodeRegisterIn, request: Request):
        try:
            return await nodes_store.register(
                data.code,
                data.agentInfo,
                _client_ip(request),
            )
        except NodeStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @agent_router.post("/heartbeat", response_model=HeartbeatOut)
    async def agent_heartbeat(
        data: HeartbeatIn,
        request: Request,
        node: NodeDoc = Depends(require_node),
    ):
        now = clock()
        sched = await get_scheduler_settings(settings_store)
        try:
            await nodes_store.record_heartbeat(
                node.id,
                data.reported,
                _client_ip(request),
                offline_after_seconds=sched.offlineAfterSeconds,
                now=now,
            )
        except NodeStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

        revoke: list[str] = []
        new_expiry = now + timedelta(seconds=sched.leaseSeconds)
        for item in data.runningTasks:
            tid_str = item if isinstance(item, str) else item.taskId
            reported_lease = None if isinstance(item, str) else item.leaseId
            try:
                tid = UUID(tid_str)
                lease_uuid = UUID(reported_lease) if reported_lease else None
            except ValueError:
                revoke.append(tid_str)
                continue

            if lease_uuid is None:
                revoke.append(tid_str)
                continue
            renewed = await task_queue.coll.update_one(
                {
                    "_id": tid,
                    "executor": "agent",
                    "nodeId": node.id,
                    "lease.id": lease_uuid,
                    "lease.expiresAt": {"$gt": clock()},
                    "state": {"$in": _REPORTING_STATES},
                    "startedAt": {"$ne": None},
                },
                {"$max": {"lease.expiresAt": new_expiry}},
            )
            if not renewed.matched_count:
                revoke.append(tid_str)

        assign: list[dict[str, Any]] = []
        commands: dict[str, Literal["pause", "resume", "stop", "cancel"]] = {}
        cursor = task_queue.coll.find(
            {
                "executor": "agent",
                "nodeId": node.id,
                "state": {"$in": list(ACTIVE_TASK_STATES)},
            }
        )
        async for doc in cursor:
            task = CrawlTaskDoc.from_doc(doc)
            if (
                task.lease is None
                or task.lease.expiresAt <= clock()
                or str(task.id) in revoke
            ):
                continue
            if task.state == "assigned":
                if task.lease.ackDeadline > clock():
                    try:
                        spec = await agent_executor.build_task_spec(task)
                    # pylint: disable=broad-exception-caught
                    except Exception:
                        # e.g. the workflow was deleted. An error response would
                        # cost this node the leases of all its other crawls.
                        logger.exception(
                            "sd_agent_task_spec_failed", task_id=str(task.id)
                        )
                        await reject_assignment(task, sched)
                        continue
                    # Pin the template actually sent. Later workflow edits must not
                    # invalidate an in-flight segment or change its allowed name.
                    template = spec["env"]["STORE_FILENAME"]
                    pinned = await task_queue.coll.update_one(
                        {
                            "_id": task.id,
                            "state": "assigned",
                            "lease.id": task.lease.id,
                            "lease.storeFilename": {"$in": [None, template]},
                            "lease.ackDeadline": {"$gt": clock()},
                            "lease.expiresAt": {"$gt": clock()},
                        },
                        {"$set": {"lease.storeFilename": template}},
                    )
                    if pinned.matched_count:
                        assign.append(spec)
                continue
            cmd = _desired_command(task)
            if cmd is not None:
                commands[str(task.id)] = cmd

        return HeartbeatOut(
            assign=assign,
            commands=commands,
            revoke=revoke,
            settings={
                "heartbeatSeconds": sched.heartbeatSeconds,
                "leaseSeconds": sched.leaseSeconds,
            },
        )

    @agent_router.post("/tasks/{task_id}/ack")
    async def agent_task_ack(
        task_id: UUID,
        data: TaskAckIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}

        now = clock()
        db_crawl_id = task.qaSourceCrawlId or task.crawlId
        is_qa = task.type == "qa"
        if crawl_ops is not None:
            await crawl_ops.update_crawl_state_if_allowed(
                db_crawl_id,
                is_qa,
                state="running",
                allowed_from=RUNNING_AND_WAITING_STATES,
            )
            if event_webhook_ops is not None:
                lut = await crawl_ops.get_crawl_exec_last_update_time(
                    db_crawl_id, is_qa
                )
                if not lut:
                    crawl_doc = await task_queue.mdb["crawls"].find_one(
                        {"_id": db_crawl_id}, {"manual": 1}
                    )
                    scheduled = not bool((crawl_doc or {}).get("manual", True))
                    await crawl_lifecycle.record_first_crawl_start(
                        crawl_ops,
                        event_webhook_ops,
                        crawl_id=task.crawlId,
                        db_crawl_id=db_crawl_id,
                        is_qa=is_qa,
                        oid=task.oid,
                        qa_source_crawl_id=task.qaSourceCrawlId,
                        scheduled=scheduled,
                        now=now,
                    )
        else:
            await task_queue.mdb["crawls"].update_one(
                {
                    "_id": db_crawl_id,
                    "state": {"$in": list(RUNNING_AND_WAITING_STATES)},
                },
                {"$set": {"state": "running"}},
            )
        assert task.lease is not None
        return {
            "ok": True,
            "state": "running",
            "leaseSeconds": (task.lease.expiresAt - now).total_seconds(),
        }

    @agent_router.post("/tasks/{task_id}/progress")
    async def agent_task_progress(
        task_id: UUID,
        data: TaskProgressIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}

        now = clock()
        db_crawl_id = task.qaSourceCrawlId or task.crawlId
        is_qa = task.type == "qa"

        await _ingest_pages_and_logs(
            task_queue,
            task,
            data,
            page_ops=page_ops,
            crawl_log_ops=crawl_log_ops,
            now=now,
        )

        if data.execSeconds > 0:
            if crawl_ops is not None and org_ops is not None:
                await crawl_lifecycle.increment_crawl_exec_time(
                    crawl_ops,
                    org_ops,
                    db_crawl_id=db_crawl_id,
                    is_qa=is_qa,
                    oid=task.oid,
                    exec_time=data.execSeconds,
                    now=now,
                )
            else:
                await task_queue.mdb["crawls"].update_one(
                    {"_id": db_crawl_id},
                    {
                        "$inc": {"crawlExecSeconds": data.execSeconds},
                        "$set": {"_lut": now},
                    },
                )

        if data.stats is not None:
            crawl_stats = _build_crawl_stats(data.stats)
            pending_size = (
                data.stats.pendingSize
                if data.stats.pendingSize is not None
                else data.stats.size
            )
            await task_queue.mdb["crawls"].update_one(
                {"_id": db_crawl_id},
                {
                    "$set": {
                        "stats": crawl_stats.model_dump(),
                        "pendingSize": pending_size,
                    }
                },
            )

        await _apply_progress_state(
            task_queue, task, data, db_crawl_id=db_crawl_id, now=now
        )
        desired = await _evaluate_progress_stopping(
            task_queue,
            task,
            data,
            crawl_ops=crawl_ops,
            org_ops=org_ops,
            now=now,
        )
        return {"ok": True, "desired": desired.model_dump()}

    @agent_router.post(
        "/tasks/{task_id}/uploads", response_model=UploadSessionOut | dict[str, bool]
    )
    async def agent_create_upload(
        task_id: UUID,
        data: TaskUploadCreateIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}

        store_filename, max_crawl_size, _, _ = await _resolve_task_config_meta(task)
        if max_crawl_size == 0:
            crawl_doc = await task_queue.mdb["crawls"].find_one(
                {"_id": task.crawlId}, {"maxCrawlSize": 1}
            )
            if crawl_doc:
                max_crawl_size = int(crawl_doc.get("maxCrawlSize") or 0)
        try:
            return await upload_sessions.create_session(
                task,
                data.key,
                data.multipart,
                store_filename=store_filename,
                max_crawl_size=max_crawl_size,
            )
        except UploadSessionError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @agent_router.post("/tasks/{task_id}/uploads/{sid}/parts")
    async def agent_presign_parts(
        task_id: UUID,
        sid: UUID,
        data: TaskUploadPartsIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}
        try:
            session = await upload_sessions.get_session_for_task(sid, task)
            urls, expires_at = await upload_sessions.presign_parts(
                session, data.partNumbers
            )
            return {"urls": urls, "expiresAt": expires_at}
        except UploadSessionError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @agent_router.post("/tasks/{task_id}/uploads/{sid}/complete")
    async def agent_complete_upload(
        task_id: UUID,
        sid: UUID,
        data: TaskUploadCompleteIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}
        try:
            session = await upload_sessions.get_session_for_task(sid, task)
            parts = [p.to_part_dict() for p in data.parts]
            updated = await upload_sessions.complete_multipart(session, parts)
            return {"ok": True, "state": updated.state}
        except UploadSessionError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @agent_router.post("/tasks/{task_id}/files")
    async def agent_accept_file(
        task_id: UUID,
        data: TaskFileIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}

        store_filename, _, _, _ = await _resolve_task_config_meta(task)
        try:
            ok, error_code = await upload_sessions.verify_and_accept_file(
                task,
                data.key,
                data.size,
                data.hash,
                crawl_ops=crawl_ops,
                storage_ops=storage_ops,
                org_ops=org_ops,
                crawl_log_ops=crawl_log_ops,
                store_filename=store_filename,
            )
        except UploadSessionError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

        if not ok:
            raise HTTPException(status_code=400, detail=error_code or "upload_rejected")

        if on_file_accepted is not None:
            await on_file_accepted(task, data.key)
        else:
            system = await settings_store.get_system()
            registry = (
                getattr(storage_ops, "registry", None) or upload_sessions.registry
            )
            if (
                system.storage.deepCheckNewUploads
                and task.storageId
                and registry is not None
            ):
                try:
                    await StorageOpsService(task_queue.mdb, registry).create(
                        StorageOpIn(
                            type=StorageOpType.VERIFY,
                            source=task.storageId,
                            orgId=task.oid,
                            kind=FileCheckKind.DEEP,
                        ),
                        trigger="schedule",
                    )
                except StorageRegistryError as exc:
                    if exc.code != "storage_op_conflict":
                        logger.warning(
                            "sd_agent_deep_check_enqueue_failed",
                            storage_id=task.storageId,
                            error=exc.code,
                        )

        return {"ok": True, "key": data.key, "size": data.size}

    @agent_router.post("/tasks/{task_id}/downloads")
    async def agent_presign_download(
        task_id: UUID,
        data: TaskDownloadIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}

        _, _, profile_key, profile_storage_id = await _resolve_task_config_meta(task)
        try:
            url, expires_at = await upload_sessions.presign_profile_download(
                task,
                data.key,
                expected_profile_key=profile_key,
                profile_storage_id=profile_storage_id,
            )
            return {"url": url, "expiresAt": expires_at}
        except UploadSessionError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @agent_router.post("/tasks/{task_id}/dedupe")
    async def agent_dedupe_lookup(
        task_id: UUID,
        data: TaskDedupeIn,
        node: NodeDoc = Depends(require_node),
    ):
        task = await task_queue.get_task(task_id)
        if not _has_active_lease(task, node.id, data.leaseId, clock()):
            raise HTTPException(status_code=409, detail="lease_revoked")
        assert task is not None
        crawl = await task_queue.mdb["crawls"].find_one(
            {"_id": task.crawlId, "oid": task.oid, "deleting": None},
            {"oid": 1, "dedupeCollId": 1},
        )
        if task.type != "crawl" or not crawl:
            return {"found": {}}
        return {"found": await dedupe.lookup(task_queue.mdb, crawl, data.hashes)}

    @agent_router.post("/tasks/{task_id}/finished")
    async def agent_task_finished(
        task_id: UUID,
        data: TaskFinishedIn,
        node: NodeDoc = Depends(require_node),
    ):
        task, duplicate = await validate_lease_and_seq(task_id, node, data)
        if duplicate:
            return {"duplicate": True}

        final_state: TYPE_NON_RUNNING_STATES | None = None
        retry_reason = f"exit:{data.exitCode}"
        if task.desired.cancel or data.reason == "canceled":
            final_state = "canceled"
        elif (
            task.desired.stop
            and task.pauseExpired
            and (data.exitCode == 0 or data.reason in SUCCESSFUL_STATES)
        ):
            final_state = "stopped_pause_expired"
        elif data.reason in SUCCESSFUL_STATES:
            final_state = data.reason  # type: ignore[assignment]
        elif data.exitCode in (14, 15) or data.reason in ("time-limit", "size-limit"):
            final_state = "complete"
        elif data.exitCode == 0:
            final_state = "stopped_by_user" if task.desired.stop else "complete"

        if final_state in SUCCESSFUL_STATES and task.type == "crawl":
            # The crawler exits normally even when registering its archive was
            # refused. As in Kubernetes, no files means the crawl failed, or was
            # canceled if it was stopped before finishing a page.
            crawl = await task_queue.mdb["crawls"].find_one(
                {"_id": task.crawlId}, {"files": {"$slice": 1}, "stats": 1}
            )
            if crawl and not crawl.get("files"):
                retry_reason = "no_files"
                done = (crawl.get("stats") or {}).get("done") or (
                    data.finalStats and data.finalStats.done
                )
                stopped = task.desired.stop or final_state != "complete"
                final_state = "canceled" if stopped and not done else None

        if final_state is None:
            sched = await get_scheduler_settings(settings_store)
            max_attempts = (
                task.maxAttempts if task.maxAttempts != 3 else sched.maxAttempts
            )
            if task.attempt < max_attempts and not task.desired.stop:
                now = clock()
                requeued = await AgentExecutor.requeue_task_with_backoff(
                    task_queue,
                    task,
                    retry_backoff_seconds=sched.retryBackoffSeconds,
                    reason=retry_reason,
                    now=now,
                    extra_filter={
                        "lease.expiresAt": {"$gt": now},
                        "desired.cancel": False,
                        "desired.stop": False,
                    },
                )
                if not requeued:
                    raise HTTPException(status_code=409, detail="lease_revoked")
                return {"ok": True, "state": "queued", "requeued": True}
            final_state = (
                "failed_not_logged_in" if data.reason == "not_logged_in" else "failed"
            )

        finish = Finish(
            leaseId=data.leaseId,
            state=final_state,
            at=clock(),
            stats=_build_crawl_stats(data.finalStats)
            if data.finalStats and data.finalStats.model_fields_set
            else None,
            profileUpdate=data.finalStats.profileUpdate if data.finalStats else None,
        )
        if not await finalizer.stage(task, finish, seq=data.seq):
            raise HTTPException(status_code=409, detail="lease_revoked")
        done = await finalizer.resume(task.id, finish.id)
        return {
            "ok": True,
            "state": final_state if done else "finishing",
            "requeued": False,
        }

    # ------------------------------------------------------------------
    # Superuser admin routes (/api/sd/nodes*)
    # ------------------------------------------------------------------
    nodes_router = APIRouter(prefix="/sd", tags=["stardream"])

    def site_origin(request: Request) -> str:
        # Nodes accept only https. A proxy that sends no X-Forwarded-Proto makes
        # the request look like http, so the configured address comes first.
        return (default_origin or str(request.base_url)).rstrip("/")

    @nodes_router.get("/nodes", response_model=list[NodeOut])
    async def list_nodes(_: User = Depends(superuser)):
        sched = await get_scheduler_settings(settings_store)
        return await nodes_store.list_nodes(
            offline_after_seconds=sched.offlineAfterSeconds
        )

    @nodes_router.post("/nodes", response_model=NodeCreateOut)
    async def create_node(
        data: NodeCreateIn,
        request: Request,
        user: User = Depends(superuser),
    ):
        origin = site_origin(request)
        return await nodes_store.create_node(data, actor=user, main_url=origin)

    @nodes_router.patch("/nodes/{node_id}", response_model=NodeOut)
    async def update_node(
        node_id: str,
        data: NodeUpdateIn,
        user: User = Depends(superuser),
    ):
        try:
            await nodes_store.update_node(node_id, data, actor=user)
            sched = await get_scheduler_settings(settings_store)
            return await nodes_store.get_node_out(
                node_id, offline_after_seconds=sched.offlineAfterSeconds
            )
        except NodeStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @nodes_router.post("/nodes/{node_id}/rotate", response_model=NodeCreateOut)
    async def rotate_node_code(
        node_id: str,
        request: Request,
        user: User = Depends(superuser),
    ):
        origin = site_origin(request)
        try:
            return await nodes_store.rotate_code(node_id, actor=user, main_url=origin)
        except NodeStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @nodes_router.post("/nodes/{node_id}/revoke", response_model=NodeOut)
    async def revoke_node(node_id: str, user: User = Depends(superuser)):
        try:
            await nodes_store.revoke_node(node_id, actor=user)
            sched = await get_scheduler_settings(settings_store)
            return await nodes_store.get_node_out(
                node_id, offline_after_seconds=sched.offlineAfterSeconds
            )
        except NodeStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc

    @nodes_router.delete("/nodes/{node_id}", response_model=SuccessResponse)
    async def delete_node(node_id: str, user: User = Depends(superuser)):
        try:
            await nodes_store.delete_node(node_id, actor=user)
        except NodeStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.code) from exc
        return {"success": True}

    app.include_router(agent_router)
    app.include_router(nodes_router)
