"""Runtime settings kept in MongoDB (``sd_settings``), editable without restarts.

One document per group: ``_id`` ``system`` here (design 7.2); ``branding`` and
``telegram`` come in later phases. Reads are cached for ``ttl`` seconds.
Fields missing from the stored document fall back to model defaults, so a new
setting needs no migration.
"""

import os
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Annotated, Any, Literal

from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

GIB = 1024**3
TIB = 1024**4

SETTINGS_COLLECTION = "sd_settings"
SYSTEM_ID = "system"


class StorageSettings(BaseModel):
    """Storage policy."""

    highWatermarkPercent: int = Field(default=90, ge=50, le=100)
    nominalUnlimitedBytes: int = Field(default=TIB, gt=0)
    replicaCount: Annotated[int, Field(ge=0)] | Literal["all"] = 0
    healthIntervalMinutes: int = Field(default=5, ge=1, le=1440)
    quickCheckCron: str = "0 3 * * 0"
    deepCheckNewUploads: bool = True
    deepCheckMaxMBps: int = Field(default=20, ge=1)
    deleteSourceAfterDays: int = Field(default=7, ge=0)
    maxUploadBytes: int = Field(default=50 * GIB, gt=0)


class SecuritySettings(BaseModel):
    """Outbound connection rules."""

    # hosts/CIDRs private endpoints (webhooks, S3 storages) may use
    privateEndpointAllowlist: list[str] = []
    # hosts/CIDRs only S3 storage checks trust (in-cluster MinIO and the like);
    # webhooks never use this list, or an org owner could aim one at the bucket
    storageEndpointAllowlist: list[str] = []
    requireHttpsForAgents: bool = True


ExecutorPreference = Literal["prefer_nodes", "prefer_k8s", "k8s_only", "nodes_only"]


class SchedulerSettings(BaseModel):
    """Scheduling and lease policy."""

    globalMaxConcurrent: int = Field(default=0, ge=0)
    executorPreference: ExecutorPreference = "prefer_nodes"
    k8sExecutorEnabled: bool = True
    k8sMaxConcurrent: int = Field(default=0, ge=0)
    leaseSeconds: int = Field(default=60, ge=5)
    heartbeatSeconds: int = Field(default=15, ge=1)
    offlineAfterSeconds: int = Field(default=45, ge=5)
    offlineGraceSeconds: int = Field(default=300, ge=0)
    pausedOfflineGraceSeconds: int = Field(default=86400, ge=0)
    maxAttempts: int = Field(default=3, ge=1)
    retryBackoffSeconds: int = Field(default=60, ge=0)
    dispatchPaused: bool = False


class CrawlerResourceSettings(BaseModel):
    """Default crawler resource sizing (design 7.2)."""

    defaultBrowserWindows: int = Field(default=2, ge=1)
    agentCpuPerBrowser: float = Field(default=0.5, gt=0)
    agentMemPerBrowser: int = Field(default=1 * GIB, gt=0)
    minFreeDisk: int = Field(default=10 * GIB, ge=0)
    k8sCrawlerCpu: str | None = None
    k8sCrawlerMemory: str | None = None


class SystemSettings(BaseModel):
    """The ``system`` settings document."""

    storage: StorageSettings = Field(default_factory=StorageSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    crawlerResources: CrawlerResourceSettings = Field(
        default_factory=CrawlerResourceSettings
    )


def normalize_allowlist(entries: Iterable[str]) -> list[str]:
    """Lowercase, trim and drop blank allowlist entries (hosts are case-blind)."""
    return [e.strip().lower() for e in entries if e and e.strip()]


def env_allowlist(env: Mapping[str, str] | None = None) -> list[str]:
    """Deployment-level allowlist from SD_SSRF_ALLOWLIST (comma separated)."""
    raw = (os.environ if env is None else env).get("SD_SSRF_ALLOWLIST", "")
    return normalize_allowlist(raw.split(","))


class SettingsStore:
    """Cached access to ``sd_settings``."""

    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        ttl: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.coll = mdb[SETTINGS_COLLECTION]
        self.ttl = ttl
        self.clock = clock
        self._system: SystemSettings | None = None
        self._loaded_at = 0.0

    def invalidate(self) -> None:
        """Drop the cached copy."""
        self._system = None

    async def _read_system_doc(self) -> dict[str, Any]:
        doc = await self.coll.find_one({"_id": SYSTEM_ID}) or {}
        doc.pop("_id", None)
        return doc

    async def get_system(self) -> SystemSettings:
        """System settings, at most ``ttl`` seconds old."""
        now = self.clock()
        if self._system is None or now - self._loaded_at >= self.ttl:
            self._system = SystemSettings.model_validate(await self._read_system_doc())
            self._loaded_at = now
        return self._system

    async def update_system(self, changes: dict[str, dict[str, Any]]) -> SystemSettings:
        """Merge ``{group: {field: value}}`` into the stored document."""
        merged = await self._read_system_doc()
        for group, fields in changes.items():
            merged[group] = {**merged.get(group, {}), **fields}
        validated = SystemSettings.model_validate(merged).model_dump()
        # A concurrent update to a separate field (e.g. dispatchPaused) must
        # survive an administrator saving storage preferences.
        updates = {
            f"{group}.{field}": validated[group][field]
            for group, fields in changes.items()
            for field in fields
        }
        if updates:
            await self.coll.update_one(
                {"_id": SYSTEM_ID}, {"$set": updates}, upsert=True
            )
        self.invalidate()
        return await self.get_system()

    async def ensure_system_defaults(self, storage_overrides: dict[str, Any]) -> None:
        """Write defaults (with overrides) only if no system document exists."""
        defaults = SystemSettings(storage=StorageSettings(**storage_overrides))
        await self.coll.update_one(
            {"_id": SYSTEM_ID}, {"$setOnInsert": defaults.model_dump()}, upsert=True
        )
        self.invalidate()

    async def add_to_allowlist(self, entries: list[str]) -> None:
        """Add hosts/CIDRs to the private endpoint allowlist."""
        entries = normalize_allowlist(entries)
        if not entries:
            return
        await self.coll.update_one(
            {"_id": SYSTEM_ID},
            {"$addToSet": {"security.privateEndpointAllowlist": {"$each": entries}}},
            upsert=True,
        )
        self.invalidate()

    async def add_to_storage_allowlist(self, entries: list[str]) -> None:
        """Add hosts/CIDRs to the storage-only allowlist."""
        entries = normalize_allowlist(entries)
        if not entries:
            return
        await self.coll.update_one(
            {"_id": SYSTEM_ID},
            {"$addToSet": {"security.storageEndpointAllowlist": {"$each": entries}}},
            upsert=True,
        )
        self.invalidate()

    async def effective_allowlist(self) -> list[str]:
        """Allowlist for webhooks: stored private list plus SD_SSRF_ALLOWLIST."""
        system = await self.get_system()
        return [*system.security.privateEndpointAllowlist, *env_allowlist()]

    async def storage_allowlist(self) -> list[str]:
        """Allowlist for S3 storage checks: the webhook list plus the
        storage-only list."""
        system = await self.get_system()
        return [
            *await self.effective_allowlist(),
            *system.security.storageEndpointAllowlist,
        ]
