"""Superuser API for global task queue and scheduler controls (design 3.8)."""

from collections.abc import AsyncGenerator, Callable
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..models import User
from .audit import AuditLog
from .scheduler import get_scheduler_settings, update_scheduler_settings
from .settings import SettingsStore
from .task_queue import (
    CrawlTaskOut,
    TaskExecutor,
    TaskPage,
    TaskQueue,
    TaskQueueError,
    TaskState,
)


class TaskPriorityUpdate(BaseModel):
    """PATCH /api/sd/tasks/{id}."""

    priority: int = Field(ge=-1000, le=1000)


class SchedulerStateOut(BaseModel):
    """GET/PUT /api/sd/scheduler."""

    dispatchPaused: bool
    globalMaxConcurrent: int


class SchedulerStateUpdate(BaseModel):
    """PUT /api/sd/scheduler."""

    dispatchPaused: bool | None = None
    globalMaxConcurrent: int | None = Field(default=None, ge=0)


def _to_http(exc: TaskQueueError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.code)


# pylint: disable=too-many-arguments,too-many-locals
def init_sd_tasks_api(
    app: APIRouter,
    task_queue: TaskQueue,
    settings_store: SettingsStore,
    audit: AuditLog,
    crawl_ops: Any,
    user_dep: Callable[..., AsyncGenerator[User, None]],
) -> None:
    """Mount /sd/tasks* and /sd/scheduler on ``app``."""

    async def superuser(user: User = Depends(user_dep)) -> User:
        if not user.is_superuser:
            raise HTTPException(status_code=403, detail="not_allowed")
        return user

    router = APIRouter(prefix="/sd", tags=["stardream"])

    @router.get("/tasks", response_model=TaskPage)
    async def list_tasks(
        state: TaskState | None = None,
        executor: TaskExecutor | None = None,
        node: str | None = None,
        oid: UUID | None = None,
        page: int = Query(1, ge=1),
        pageSize: int = Query(50, ge=1, le=1000),
        _: User = Depends(superuser),
    ):
        items, total = await task_queue.list_tasks(
            state=state,
            executor=executor,
            node_id=node,
            oid=oid,
            page=page,
            page_size=pageSize,
        )
        return {"items": items, "total": total, "page": page, "pageSize": pageSize}

    @router.patch("/tasks/{task_id}", response_model=CrawlTaskOut)
    async def update_task_priority(
        task_id: UUID,
        data: TaskPriorityUpdate,
        user: User = Depends(superuser),
    ):
        try:
            task = await task_queue.update_priority(task_id, data.priority, actor=user)
        except TaskQueueError as exc:
            raise _to_http(exc) from exc
        return (await task_queue.enrich_tasks([task]))[0]

    @router.post("/tasks/{task_id}/requeue", response_model=CrawlTaskOut)
    async def requeue_task(task_id: UUID, user: User = Depends(superuser)):
        try:
            task = await task_queue.requeue_failed(task_id, actor=user)
        except TaskQueueError as exc:
            raise _to_http(exc) from exc
        return (await task_queue.enrich_tasks([task]))[0]

    @router.post("/tasks/{task_id}/cancel", response_model=CrawlTaskOut)
    async def cancel_task(task_id: UUID, user: User = Depends(superuser)):
        org_ops = getattr(crawl_ops, "orgs", None) if crawl_ops else None
        try:
            task = await task_queue.cancel_task(
                task_id, crawl_ops=crawl_ops, org_ops=org_ops, actor=user
            )
        except TaskQueueError as exc:
            raise _to_http(exc) from exc
        return (await task_queue.enrich_tasks([task]))[0]

    @router.get("/scheduler", response_model=SchedulerStateOut)
    async def get_scheduler(_: User = Depends(superuser)):
        sched = await get_scheduler_settings(settings_store)
        return {
            "dispatchPaused": sched.dispatchPaused,
            "globalMaxConcurrent": sched.globalMaxConcurrent,
        }

    @router.put("/scheduler", response_model=SchedulerStateOut)
    async def put_scheduler(
        data: SchedulerStateUpdate, user: User = Depends(superuser)
    ):
        changes = data.model_dump(exclude_none=True)
        if changes:
            sched = await update_scheduler_settings(settings_store, changes)
            await audit.record(
                "scheduler.update", "system", actor=user, details=changes
            )
        else:
            sched = await get_scheduler_settings(settings_store)
        return {
            "dispatchPaused": sched.dispatchPaused,
            "globalMaxConcurrent": sched.globalMaxConcurrent,
        }

    app.include_router(router)
