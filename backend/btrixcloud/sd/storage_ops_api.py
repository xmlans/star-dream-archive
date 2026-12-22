"""Superuser API for storage jobs and failed file checks (design 2.12)."""

from collections.abc import AsyncGenerator, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ..models import User
from .storage_api import HANDLED, to_http
from .storage_ops_models import StorageOpIn, StorageOpOut, StorageOpPage, StorageOpState
from .storage_ops_service import StorageOpsService
from .storage_verify import FileCheckOut, FileChecks


class FileCheckPage(BaseModel):
    """GET /api/sd/storages/{id}/failed-checks."""

    items: list[FileCheckOut]
    total: int
    page: int
    pageSize: int


# pylint: disable=too-many-locals
def init_sd_storage_ops_api(
    app: APIRouter,
    service: StorageOpsService,
    checks: FileChecks,
    user_dep: Callable[..., AsyncGenerator[User, None]],
) -> None:
    """Mount /sd/storage-ops* and /sd/storages/{id}/failed-checks on ``app``."""

    async def superuser(user: User = Depends(user_dep)) -> User:
        if not user.is_superuser:
            raise HTTPException(status_code=403, detail="not_allowed")
        return user

    router = APIRouter(prefix="/sd", tags=["stardream"])

    @router.post("/storage-ops", response_model=StorageOpOut)
    async def create_storage_op(data: StorageOpIn, user: User = Depends(superuser)):
        try:
            return await service.create(data, user)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.get("/storage-ops", response_model=StorageOpPage)
    async def list_storage_ops(
        state: StorageOpState | None = None,
        storageId: str | None = None,
        page: int = Query(1, ge=1),
        pageSize: int = Query(50, ge=1, le=1000),
        _: User = Depends(superuser),
    ):
        items, total = await service.list(
            state=state, storage_id=storageId, page=page, page_size=pageSize
        )
        return {"items": items, "total": total, "page": page, "pageSize": pageSize}

    @router.get("/storage-ops/{op_id}", response_model=StorageOpOut)
    async def get_storage_op(op_id: UUID, _: User = Depends(superuser)):
        try:
            return await service.get(op_id)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.post("/storage-ops/{op_id}/pause", response_model=StorageOpOut)
    async def pause_storage_op(op_id: UUID, user: User = Depends(superuser)):
        try:
            return await service.pause(op_id, user)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.post("/storage-ops/{op_id}/resume", response_model=StorageOpOut)
    async def resume_storage_op(op_id: UUID, user: User = Depends(superuser)):
        try:
            return await service.resume(op_id, user)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.post("/storage-ops/{op_id}/cancel", response_model=StorageOpOut)
    async def cancel_storage_op(op_id: UUID, user: User = Depends(superuser)):
        try:
            return await service.cancel(op_id, user)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.get("/storages/{storage_id}/failed-checks", response_model=FileCheckPage)
    async def failed_checks(
        storage_id: str,
        page: int = Query(1, ge=1),
        pageSize: int = Query(100, ge=1, le=1000),
        _: User = Depends(superuser),
    ):
        try:
            await service.registry.get(storage_id)
        except HANDLED as exc:
            raise to_http(exc) from exc
        items, total = await checks.failed(storage_id, page=page, page_size=pageSize)
        return {"items": items, "total": total, "page": page, "pageSize": pageSize}

    app.include_router(router)
