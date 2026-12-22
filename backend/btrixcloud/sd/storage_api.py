"""Superuser API for buckets and org storage policy (design 2.12)."""

from collections.abc import AsyncGenerator, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from ..models import SuccessResponse, User
from .storage_admin import StorageAdmin, StorageProbeFailed
from .storage_health import HealthCheckOut
from .storage_models import (
    OrgStoragePolicy,
    ProbeResult,
    StorageBackendIn,
    StorageBackendOut,
    StorageBackendUpdate,
    StorageTestIn,
)
from .storage_registry import StorageRegistryError
from .storage_select import StorageSelectionError

HANDLED = (StorageProbeFailed, StorageRegistryError, StorageSelectionError)


def to_http(exc: Exception) -> HTTPException:
    """Map Star Dream storage errors to HTTP errors."""
    if isinstance(exc, StorageProbeFailed):
        return HTTPException(
            status_code=400,
            detail={"code": "storage_test_failed", "result": exc.result.model_dump()},
        )
    if isinstance(exc, StorageRegistryError):
        return HTTPException(status_code=exc.status, detail=exc.code)
    if isinstance(exc, StorageSelectionError):
        return HTTPException(status_code=400, detail=exc.code)
    raise exc


# pylint: disable=too-many-locals
def init_sd_storage_api(
    app: APIRouter,
    admin: StorageAdmin,
    user_dep: Callable[..., AsyncGenerator[User, None]],
) -> None:
    """Mount /sd/storages* and /orgs/{oid}/sd-storage-policy on ``app``."""

    async def superuser(user: User = Depends(user_dep)) -> User:
        if not user.is_superuser:
            raise HTTPException(status_code=403, detail="not_allowed")
        return user

    router = APIRouter(prefix="/sd", tags=["stardream"])

    @router.get("/storages", response_model=list[StorageBackendOut])
    async def list_storages(_: User = Depends(superuser)):
        return await admin.list()

    @router.post("/storages/test", response_model=ProbeResult)
    async def test_storage(data: StorageTestIn, _: User = Depends(superuser)):
        try:
            return await admin.test(data)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.post("/storages", response_model=StorageBackendOut)
    async def create_storage(data: StorageBackendIn, user: User = Depends(superuser)):
        try:
            return await admin.create(data, user)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.patch("/storages/{storage_id}", response_model=StorageBackendOut)
    async def update_storage(
        storage_id: str, data: StorageBackendUpdate, user: User = Depends(superuser)
    ):
        try:
            return await admin.update(storage_id, data, user)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.delete("/storages/{storage_id}", response_model=SuccessResponse)
    async def delete_storage(storage_id: str, user: User = Depends(superuser)):
        try:
            await admin.delete(storage_id, user)
        except HANDLED as exc:
            raise to_http(exc) from exc
        return {"success": True}

    @router.post("/storages/{storage_id}/recalculate", response_model=StorageBackendOut)
    async def recalculate_storage(storage_id: str, _: User = Depends(superuser)):
        try:
            return await admin.recalculate(storage_id)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @router.post("/storages/{storage_id}/check-health", response_model=HealthCheckOut)
    async def check_storage_health(storage_id: str, _: User = Depends(superuser)):
        try:
            return await admin.check_health(storage_id)
        except HANDLED as exc:
            raise to_http(exc) from exc

    policy_router = APIRouter(prefix="/orgs", tags=["stardream"])

    @policy_router.get("/{oid}/sd-storage-policy", response_model=OrgStoragePolicy)
    async def get_policy(oid: UUID, _: User = Depends(superuser)):
        try:
            return await admin.registry.get_org_policy(oid)
        except HANDLED as exc:
            raise to_http(exc) from exc

    @policy_router.put("/{oid}/sd-storage-policy", response_model=OrgStoragePolicy)
    async def put_policy(
        oid: UUID, policy: OrgStoragePolicy, user: User = Depends(superuser)
    ):
        try:
            return await admin.registry.set_org_policy(oid, policy, user)
        except HANDLED as exc:
            raise to_http(exc) from exc

    app.include_router(router)
    app.include_router(policy_router)
