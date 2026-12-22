"""Public branding routes and superuser branding/system-settings API (design 7.1-7.2)."""

from collections.abc import AsyncGenerator, Callable
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from kubernetes.utils import parse_quantity
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ..models import User
from .audit import AuditLog
from .branding import (
    BrandingAssetKind,
    BrandingSettings,
    BrandingStore,
    BrandingUpdate,
    IndexHtmlCache,
)
from .cron import CronError, parse_cron
from .seo import SeoPages, pick_text_language
from .settings import (
    SYSTEM_ID,
    ExecutorPreference,
    SettingsStore,
    SystemSettings,
    normalize_allowlist,
)

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


def _reject_explicit_nulls(
    model: BaseModel, *, nullable_fields: frozenset[str] = frozenset()
) -> None:
    for field_name in model.model_fields_set:
        if field_name not in nullable_fields and getattr(model, field_name) is None:
            raise ValueError(f"{field_name} cannot be null")


class StorageSettingsUpdate(BaseModel):
    """Partial update for ``SystemSettings.storage``."""

    model_config = ConfigDict(extra="forbid")

    highWatermarkPercent: int | None = Field(default=None, ge=50, le=100)
    nominalUnlimitedBytes: int | None = Field(default=None, gt=0)
    replicaCount: Annotated[int, Field(ge=0)] | Literal["all"] | None = None
    healthIntervalMinutes: int | None = Field(default=None, ge=1, le=1440)
    quickCheckCron: str | None = None
    deepCheckNewUploads: bool | None = None
    deepCheckMaxMBps: int | None = Field(default=None, ge=1)
    deleteSourceAfterDays: int | None = Field(default=None, ge=0)
    maxUploadBytes: int | None = Field(default=None, gt=0)

    @field_validator("quickCheckCron")
    @classmethod
    def _validate_cron(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        try:
            parse_cron(stripped)
        except CronError as exc:
            raise ValueError(f"invalid cron expression: {exc}") from exc
        return stripped

    @model_validator(mode="after")
    def _no_nulls(self) -> "StorageSettingsUpdate":
        _reject_explicit_nulls(self)
        return self


class SecuritySettingsUpdate(BaseModel):
    """Partial update for ``SystemSettings.security``."""

    model_config = ConfigDict(extra="forbid")

    privateEndpointAllowlist: list[str] | None = None
    storageEndpointAllowlist: list[str] | None = None
    requireHttpsForAgents: bool | None = None

    @field_validator("privateEndpointAllowlist", "storageEndpointAllowlist")
    @classmethod
    def _clean_allowlist(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return normalize_allowlist(value)

    @model_validator(mode="after")
    def _no_nulls(self) -> "SecuritySettingsUpdate":
        _reject_explicit_nulls(self)
        return self


class SchedulerSettingsUpdate(BaseModel):
    """Partial update for ``SystemSettings.scheduler``."""

    model_config = ConfigDict(extra="forbid")

    globalMaxConcurrent: int | None = Field(default=None, ge=0)
    executorPreference: ExecutorPreference | None = None
    k8sExecutorEnabled: bool | None = None
    k8sMaxConcurrent: int | None = Field(default=None, ge=0)
    leaseSeconds: int | None = Field(default=None, ge=5)
    heartbeatSeconds: int | None = Field(default=None, ge=1)
    offlineAfterSeconds: int | None = Field(default=None, ge=5)
    offlineGraceSeconds: int | None = Field(default=None, ge=0)
    pausedOfflineGraceSeconds: int | None = Field(default=None, ge=0)
    maxAttempts: int | None = Field(default=None, ge=1)
    retryBackoffSeconds: int | None = Field(default=None, ge=0)
    dispatchPaused: bool | None = None

    @model_validator(mode="after")
    def _no_nulls(self) -> "SchedulerSettingsUpdate":
        _reject_explicit_nulls(self)
        return self


class CrawlerResourceSettingsUpdate(BaseModel):
    """Partial update for ``SystemSettings.crawlerResources``."""

    model_config = ConfigDict(extra="forbid")

    defaultBrowserWindows: int | None = Field(default=None, ge=1)
    agentCpuPerBrowser: float | None = Field(default=None, gt=0)
    agentMemPerBrowser: int | None = Field(default=None, gt=0)
    minFreeDisk: int | None = Field(default=None, ge=0)
    k8sCrawlerCpu: str | None = None
    k8sCrawlerMemory: str | None = None

    @field_validator("k8sCrawlerCpu", "k8sCrawlerMemory", mode="before")
    @classmethod
    def _clean_k8s_limit(cls, value: object, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("resource limit must be a string")
        trimmed = value.strip()
        if not trimmed:
            return None
        try:
            quantity = parse_quantity(trimmed)
        except (ValueError, ArithmeticError) as exc:
            raise ValueError("invalid Kubernetes resource quantity") from exc
        if not quantity.is_finite() or quantity <= 0 or quantity > 2**63 - 1:
            raise ValueError("resource quantity must be positive and finite")
        if info.field_name == "k8sCrawlerMemory" and quantity != int(quantity):
            raise ValueError("memory must represent whole bytes")
        if info.field_name == "k8sCrawlerCpu" and quantity * 1000 < 1:
            raise ValueError("CPU must be at least one millicore")
        return trimmed

    @model_validator(mode="after")
    def _no_nulls(self) -> "CrawlerResourceSettingsUpdate":
        _reject_explicit_nulls(
            self, nullable_fields=frozenset({"k8sCrawlerCpu", "k8sCrawlerMemory"})
        )
        return self


class SystemSettingsUpdate(BaseModel):
    """Partial update across ``SystemSettings`` groups."""

    model_config = ConfigDict(extra="forbid")

    storage: StorageSettingsUpdate | None = None
    security: SecuritySettingsUpdate | None = None
    scheduler: SchedulerSettingsUpdate | None = None
    crawlerResources: CrawlerResourceSettingsUpdate | None = None

    @model_validator(mode="after")
    def _no_nulls(self) -> "SystemSettingsUpdate":
        _reject_explicit_nulls(self)
        return self


async def _read_upload_payload(request: Request) -> tuple[bytes, str | None]:
    content_type = request.headers.get("content-type", "")
    if content_type.lower().startswith("multipart/form-data"):
        form = await request.form()
        try:
            uploaded = form.get("file")
            if uploaded is None or isinstance(uploaded, str):
                raise HTTPException(status_code=400, detail="missing_asset_file")
            data = await uploaded.read()
            return data, uploaded.content_type
        finally:
            await form.close()
    return await request.body(), content_type or None


# pylint: disable=too-many-arguments,too-many-locals
def init_sd_settings_api(
    app: APIRouter,
    mdb: AsyncIOMotorDatabase,
    settings_store: SettingsStore,
    branding_store: BrandingStore,
    audit: AuditLog,
    current_active_user: Callable[..., AsyncGenerator[User, None]],
    *,
    index_cache: IndexHtmlCache | None = None,
    seo: SeoPages | None = None,
) -> None:
    """Mount public ``/sd/branding*``, ``/sd/index.html``, and superuser ``/sd/settings``."""
    active_index_cache = index_cache or IndexHtmlCache(branding_store)
    seo_pages = seo or SeoPages(mdb, branding_store)
    branding_store.register_invalidator(active_index_cache.invalidate)

    async def superuser(user: User = Depends(current_active_user)) -> User:
        if not user.is_superuser:
            raise HTTPException(status_code=403, detail="not_allowed")
        return user

    router = APIRouter(prefix="/sd", tags=["stardream"])

    @router.get("/branding", response_model=BrandingSettings)
    async def get_branding():
        return await branding_store.get_branding()

    @router.get("/branding/{kind}")
    async def get_branding_asset(kind: BrandingAssetKind, request: Request):
        asset = await branding_store.get_asset(kind)
        if asset is None:
            raise HTTPException(status_code=404, detail="asset_not_found")
        etag = f'"{asset.sha256}"'
        headers: dict[str, str] = {
            "Cache-Control": "public, max-age=300",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
        }
        if asset.content_type == "image/svg+xml":
            headers["Content-Security-Policy"] = "default-src 'none'"
        if_none_match = request.headers.get("if-none-match", "").strip()
        if if_none_match in (etag, asset.sha256):
            return Response(status_code=304, headers=headers)
        return Response(
            content=asset.data,
            media_type=asset.content_type,
            headers=headers,
        )

    @router.get("/index.html", response_class=HTMLResponse)
    async def get_rewritten_index(request: Request):
        content = await active_index_cache.get_html()
        status = 200
        # NGINX passes the address that the visitor opened. An older NGINX
        # config doesn't, and a wrong canonical address is worse than none.
        uri = request.headers.get("x-sd-page")
        lang = pick_text_language(request.headers.get("accept-language", ""))
        try:
            if uri:
                page = await seo_pages.find(uri, lang)
                content = await seo_pages.render(content, page, lang)
                status = page.status
        except Exception:  # pylint: disable=broad-exception-caught
            # The page works without this, so a database error must not block it.
            logger.exception("seo_metadata_failed")
        return HTMLResponse(
            content=content,
            status_code=status,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache", "Vary": "Accept-Language"},
        )

    @router.get("/sitemap.xml")
    async def get_sitemap():
        body = await seo_pages.sitemap()
        if body is None:
            raise HTTPException(status_code=404, detail="app_origin_not_set")
        return Response(
            content=body,
            media_type="application/xml",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @router.put("/branding", response_model=BrandingSettings)
    async def put_branding(
        data: BrandingUpdate,
        user: User = Depends(superuser),
    ):
        return await branding_store.update_branding(data, mdb, audit=audit, actor=user)

    @router.post("/branding/{kind}", response_model=BrandingSettings)
    async def post_branding_asset(
        kind: BrandingAssetKind,
        request: Request,
        user: User = Depends(superuser),
    ):
        content, content_type = await _read_upload_payload(request)
        return await branding_store.upload_asset(
            kind, content, content_type, audit=audit, actor=user
        )

    @router.delete("/branding/{kind}", response_model=BrandingSettings)
    async def delete_branding_asset(
        kind: BrandingAssetKind,
        user: User = Depends(superuser),
    ):
        return await branding_store.delete_asset(kind, audit=audit, actor=user)

    @router.get("/settings", response_model=SystemSettings)
    async def get_settings(_: User = Depends(superuser)):
        return await settings_store.get_system()

    @router.put("/settings", response_model=SystemSettings)
    async def put_settings(
        data: SystemSettingsUpdate,
        user: User = Depends(superuser),
    ):
        changes: dict[str, dict[str, Any]] = {}
        for group_name in data.model_fields_set:
            group_val = getattr(data, group_name)
            if group_val is not None:
                group_changes = group_val.model_dump(exclude_unset=True)
                if group_changes:
                    changes[group_name] = group_changes
        if not changes:
            return await settings_store.get_system()
        updated = await settings_store.update_system(changes)
        await audit.record("settings.update", SYSTEM_ID, actor=user, details=changes)
        return updated

    app.include_router(router)
