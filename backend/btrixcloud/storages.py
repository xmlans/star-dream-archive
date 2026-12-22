"""
Storage API
"""

import asyncio
import heapq
import json
import os
import time
import zlib
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
)
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from itertools import chain
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit
from uuid import UUID
from zipfile import ZipInfo

import structlog
import aiobotocore.session
import pymongo
import requests
from aiobotocore.config import AioConfig
from fastapi import APIRouter, Depends, HTTPException
from remotezip import RemoteZip
from stream_zip import NO_COMPRESSION_64, Method, stream_zip
from types_aiobotocore_s3 import S3Client as AIOS3Client
from types_aiobotocore_s3.type_defs import CompletedPartTypeDef

from .models import (
    PRESIGN_DURATION_SECONDS,
    AddedResponseName,
    BaseFile,
    CrawlFile,
    CrawlFileOut,
    DeletedResponse,
    Organization,
    OrgStorageRefs,
    PresignedUrl,
    S3Storage,
    S3StorageIn,
    StorageRef,
    SuccessResponse,
    UpdatedResponse,
    User,
)
from .sd.audit import AuditLog
from .sd.file_catalog import FileRef
from .sd.migrations import get_sd_version
from .sd.migrations.sd_0002_replica_takeover import Migration as ReplicaTakeover
from .sd.runtime import DeployMode, get_deploy_mode
from .sd.secrets import SecretBox
from .sd.settings import SettingsStore
from .sd.storage_cleanup import PendingDeletes
from .sd.storage_inflight import InflightWrites
from .sd.storage_k8s import StorageSecretSync
from .sd.storage_models import (
    StorageBackendIn,
    StorageHealth,
    StorageProvider,
    StorageRole,
    StorageStatus,
    guess_provider,
)
from .sd.storage_org_cleanup import OrgPrefixCleanup
from .sd.storage_registry import StorageRegistry, StorageRegistryError
from .sd.storage_replicas import ReplicaStore
from .sd.storage_select import Purpose, StorageSelectionError
from .utils import dt_now, get_origin, slug_from_name
from .version import __version__

if TYPE_CHECKING:
    from .crawlmanager import CrawlManagerLike
    from .orgs import OrgOps
else:
    OrgOps = CrawlManagerLike = object

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

CHUNK_SIZE = 1024 * 256

# Star Dream: until the first registry refresh of a process succeeds, retry
# this often (afterwards every registry.cache_ttl seconds)
REGISTRY_RETRY_SECONDS = 2.0

# Star Dream: short-lived processes (background jobs) try this many times,
# REGISTRY_RETRY_SECONDS apart, to load the registry before giving up
REGISTRY_INIT_ATTEMPTS = 30


# ============================================================================
# pylint: disable=broad-except,raise-missing-from,too-many-instance-attributes
# pylint: disable=too-many-public-methods, too-many-lines
def internal_frontend_origin() -> str:
    """Where the backend itself reaches relative storage paths such as /data/"""
    # Star Dream: a Compose network has service names but no namespaces
    if get_deploy_mode() == DeployMode.DOCKER:
        return os.environ.get("FRONTEND_ORIGIN", "http://frontend").rstrip("/")
    origin = os.environ.get("FRONTEND_ORIGIN", "http://browsertrix-cloud-frontend")
    return f"{origin}.{os.environ.get('DEFAULT_NAMESPACE', 'default')}"


class StorageOps:
    """All storage handling, download/upload operations"""

    default_storages: dict[str, S3Storage] = {}

    default_primary: StorageRef | None = None

    default_replicas: list[StorageRef] = []

    org_ops: OrgOps
    crawl_manager: CrawlManagerLike

    frontend_origin: str

    expire_at_duration_seconds: int
    signed_duration_delta: timedelta

    def __init__(self, org_ops, crawl_manager, mdb) -> None:
        self.org_ops = org_ops
        self.crawl_manager = crawl_manager

        self.presigned_urls = mdb["presigned_urls"]

        # renew when <25% of time remaining
        self.expire_at_duration_seconds = int(PRESIGN_DURATION_SECONDS * 0.75)
        self.signed_duration_delta = timedelta(seconds=self.expire_at_duration_seconds)

        self.frontend_origin = internal_frontend_origin()

        self.default_storages = {}
        self.default_primary = None
        self.default_replicas = []

        self.local_minio_access_path = os.environ.get("LOCAL_MINIO_ACCESS_PATH")
        self.presign_batch_size = int(os.environ.get("PRESIGN_BATCH_SIZE", 8))

        deploy_mode = get_deploy_mode()
        storages_json_path = os.environ.get("STORAGES_JSON")
        if deploy_mode == DeployMode.DOCKER and not (storages_json_path or "").strip():
            storage_list = []
        else:
            with open(os.environ["STORAGES_JSON"], encoding="utf-8") as fh:
                storage_list = json.loads(fh.read())

        # Star Dream: Helm's s3_provider per storage (upstream wrote it to the
        # crawler Secret as STORE_S3_PROVIDER); the sd_0001 import keeps it
        self.helm_s3_providers: dict[str, str | None] = {}

        for storage in storage_list:
            name = storage.get("name")
            name = slug_from_name(name)
            self.helm_s3_providers[name] = storage.get("s3_provider")
            type_ = storage.get("type", "s3")
            if type_ == "s3":
                self.default_storages[name] = self._create_s3_storage(storage)
            else:
                # expand when additional storage options are supported
                raise TypeError("Only s3 storage supported for now")

            if storage.get("is_default_primary"):
                if self.default_primary:
                    raise TypeError("Only one default primary storage can be specified")

                self.default_primary = StorageRef(name=name)

            if storage.get("is_default_replica"):
                self.default_replicas.append(StorageRef(name=name))

        if not self.default_primary:
            num_storages = len(self.default_storages)
            if num_storages == 1:
                self.default_primary = StorageRef(
                    name=list(self.default_storages.keys())[0]
                )
            elif num_storages == 0:
                if deploy_mode != DeployMode.DOCKER:
                    raise TypeError("No storages specified in 'storages' key")
            else:
                raise TypeError(
                    "Multiple storages found -- set 'is_default_primary: True'"
                    "to indicate which storage should be considered default primary"
                )

        self.org_ops.set_default_primary_storage(self.default_primary)

        # Star Dream: buckets live in sd_storage_backends (design 2.1). Until
        # sd_0001 has imported them, lookups fall back to the Helm storages above.
        # Upstream still names the Helm default primary and replicas directly
        # (org file deletion, replication), so the registry never deletes them.
        protected_ids = {ref.name for ref in self.default_replicas}
        if self.default_primary:
            protected_ids.add(self.default_primary.name)
        self.sd_settings = SettingsStore(mdb)
        self.registry = StorageRegistry(
            mdb,
            SecretBox.from_env(),
            self.sd_settings,
            AuditLog(mdb),
            local_minio_access_path=self.local_minio_access_path,
            protected_ids=protected_ids,
        )
        self.secret_sync = (
            StorageSecretSync(crawl_manager)
            if get_deploy_mode() == DeployMode.K8S
            else None
        )
        self.sd_crawls = mdb["crawls"]
        # set once the first crawler Secret sync after a refresh has finished
        self.secrets_synced_once = False
        # 1B: file copies in replica buckets (design 2.8)
        self.replicas = ReplicaStore(mdb)
        # 1B: objects to delete later (old profile objects, migrated files)
        self.pending_deletes = PendingDeletes(mdb)
        # 1B: uploads in progress, checked before a bucket record is deleted
        self.inflight = InflightWrites(mdb)
        # 1B: <oid>/ prefixes to delete in every bucket after an org deletion
        self.org_cleanups = OrgPrefixCleanup(mdb)
        self._sd_replication_enabled = False

    def _lookup_default_storage(self, name: str) -> S3Storage | None:
        """Registry bucket, or Helm storage while the registry is not loaded
        (before the first refresh of this process, or before sd_0001)."""
        if self.registry.is_loaded():
            return self.registry.get_s3_storage(name)
        return self.default_storages.get(name)

    async def bootstrap_docker_storage_from_env(self) -> bool:
        """In Docker mode, create the initial 'default' pool bucket from
        SD_INIT_STORAGE_* env vars if sd_storage_backends is empty."""
        if get_deploy_mode() != DeployMode.DOCKER:
            return False
        if await self.registry.coll.count_documents({}) > 0:
            return False

        endpoint = os.environ.get("SD_INIT_STORAGE_ENDPOINT", "").strip()
        bucket = os.environ.get("SD_INIT_STORAGE_BUCKET", "").strip()
        access_key = os.environ.get("SD_INIT_STORAGE_ACCESS_KEY", "").strip()
        secret_key = os.environ.get("SD_INIT_STORAGE_SECRET_KEY", "").strip()
        if not (endpoint and bucket and access_key and secret_key):
            return False

        name = os.environ.get("SD_INIT_STORAGE_NAME", "").strip() or "default"
        region = os.environ.get("SD_INIT_STORAGE_REGION", "").strip()
        access_endpoint = (
            os.environ.get("SD_INIT_STORAGE_ACCESS_ENDPOINT_URL", "").strip() or None
        )
        raw_provider = os.environ.get("SD_INIT_STORAGE_PROVIDER", "").strip().lower()
        if raw_provider:
            try:
                provider = StorageProvider(raw_provider)
            except ValueError:
                provider = guess_provider(endpoint)
        else:
            provider = guess_provider(endpoint)

        addressing = "virtual"
        if (
            provider == StorageProvider.MINIO
            or (access_endpoint and access_endpoint.startswith("/"))
            or (
                self.local_minio_access_path
                and access_endpoint == self.local_minio_access_path
            )
        ):
            addressing = "path"

        data = StorageBackendIn(
            name=name,
            provider=provider,
            endpointUrl=endpoint,
            bucket=bucket,
            region=region,
            accessEndpointUrl=access_endpoint,
            accessAddressingStyle=addressing,
            accessKey=access_key,
            secretKey=secret_key,
            role=StorageRole.POOL,
            status=StorageStatus.ACTIVE,
        )

        hosts: list[str] = []
        endpoint_host = urlsplit(data.endpointUrl).hostname
        if endpoint_host:
            hosts.append(endpoint_host)
        if data.accessEndpointUrl and not data.accessEndpointUrl.startswith("/"):
            access_host = urlsplit(data.accessEndpointUrl).hostname
            if access_host:
                hosts.append(access_host)
        await self.sd_settings.add_to_storage_allowlist(hosts)

        try:
            await self.registry.create(
                data,
                storage_id="default",
                audit_action="storage.bootstrap",
            )
        except StorageRegistryError as exc:
            if exc.code != "storage_exists":
                raise
            await self.registry.refresh()
            return False

        logger.info(
            "sd_docker_storage_bootstrapped",
            storage_id="default",
            bucket=bucket,
        )
        return True

    async def init_registry(self, sync_secrets: bool = False) -> None:
        """Load the registry; in k8s mode optionally sync crawler Secrets."""
        await self.registry.refresh()
        if sync_secrets and self.secret_sync and self.registry.is_loaded():
            await self.secret_sync.ensure_all(self.registry)
            self.secrets_synced_once = True

    def secrets_ready(self) -> bool:
        """False while crawler Secrets are still to be created for the first
        time: k8s mode with a loaded registry and no sync finished yet. With
        nothing to sync (Docker mode, registry not initialised) there is
        nothing to wait for."""
        if not self.secret_sync or not self.registry.is_loaded():
            return True
        return self.secrets_synced_once

    async def init_registry_with_retry(
        self,
        attempts: int = REGISTRY_INIT_ATTEMPTS,
        *,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        """Load the registry once, for processes without a refresh loop
        (background jobs). Retries every REGISTRY_RETRY_SECONDS; after
        ``attempts`` failures the last error is raised, so the job fails
        instead of running without knowing where files live."""
        for attempt in range(1, attempts + 1):
            try:
                await self.init_registry()
                return
            # pylint: disable=broad-exception-caught
            except Exception:
                if attempt >= attempts:
                    raise
                logger.exception(
                    "sd_storage_registry_init_failed",
                    attempt=attempt,
                    attempts=attempts,
                    unstructured_message=(
                        f"Storage registry load failed (attempt {attempt} of "
                        f"{attempts}), retrying"
                    ),
                )
            await sleep(REGISTRY_RETRY_SECONDS)

    def registry_refresh_delay(self) -> float:
        """Seconds until the next refresh: short until the first one succeeded."""
        if not self.registry.has_refreshed():
            return REGISTRY_RETRY_SECONDS
        return self.registry.cache_ttl

    async def run_registry_refresh_loop(
        self,
        sync_secrets: bool = False,
        *,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        """Keep the registry cache (and Secrets) fresh; never returns."""
        while True:
            try:
                await self.init_registry(sync_secrets)
            # pylint: disable=broad-exception-caught
            except Exception:
                logger.exception(
                    "sd_storage_registry_refresh_failed",
                    unstructured_message="Storage registry refresh failed",
                )
            await sleep(self.registry_refresh_delay())

    async def ensure_storage_secret(self, ref: StorageRef) -> None:
        """Make sure the crawler Secret for ``ref`` exists (k8s mode)."""
        if not self.secret_sync or ref.custom or not self.registry.is_loaded():
            return
        backend = self.registry.get_cached_backend(ref.name)
        s3storage = self.registry.get_s3_storage(ref.name)
        if not (backend and s3storage):
            # added after this process last loaded the registry (background
            # jobs load once): refresh once and look again
            await self.registry.refresh()
            backend = self.registry.get_cached_backend(ref.name)
            s3storage = self.registry.get_s3_storage(ref.name)
        if backend and s3storage:
            await self.secret_sync.ensure(backend, s3storage)

    def _require_registry_refreshed(self) -> None:
        """Before the first refresh nobody knows whether the registry is
        initialised, so neither it nor the Helm storages may pick a bucket."""
        if not self.registry.has_refreshed():
            raise HTTPException(status_code=503, detail="storage_registry_not_ready")

    async def select_storage_ref(
        self, org: Organization, purpose: Purpose
    ) -> StorageRef:
        """Bucket for a new file (design 2.4); HTTP 400 if none is writable,
        503 before the first registry refresh of this process."""
        self._require_registry_refreshed()
        if not self.registry.is_loaded():
            if get_deploy_mode() == DeployMode.DOCKER and not self.default_storages:
                raise HTTPException(status_code=400, detail="storage_unavailable")
            if not org.storage:
                raise HTTPException(status_code=400, detail="storage_unavailable")
            return org.storage
        try:
            storage_id = await self.registry.select_primary(org.id, purpose)
        except StorageSelectionError as exc:
            raise HTTPException(status_code=400, detail=exc.code) from exc
        return StorageRef(name=storage_id)

    async def select_crawl_storage_ref(
        self, org: Organization, profile_storage: StorageRef | None
    ) -> StorageRef:
        """Crawls that load a browser profile must write to the profile's bucket:
        the crawler reads the profile from its own bucket (``--profile @file``)."""
        self._require_registry_refreshed()
        if profile_storage and not profile_storage.custom and self.registry.is_loaded():
            try:
                await self.registry.require_writable(profile_storage.name)
            except StorageSelectionError as exc:
                raise HTTPException(status_code=400, detail=exc.code) from exc
            return profile_storage
        return await self.select_storage_ref(org, "crawl")

    async def select_profile_storage_ref(
        self, org: Organization, base_profile_storage: StorageRef | None
    ) -> StorageRef:
        """Profile browsers load the base profile from their bucket, and the
        result is committed later from another request, so the choice is
        deterministic."""
        self._require_registry_refreshed()
        if not self.registry.is_loaded():
            if get_deploy_mode() == DeployMode.DOCKER and not self.default_storages:
                raise HTTPException(status_code=400, detail="storage_unavailable")
            if not org.storage:
                raise HTTPException(status_code=400, detail="storage_unavailable")
            return org.storage
        try:
            if base_profile_storage and not base_profile_storage.custom:
                await self.registry.require_writable(base_profile_storage.name)
                return base_profile_storage
            storage_id = await self.registry.select_stable(
                org.id, "profile", prefer=org.storage.name if org.storage else None
            )
        except StorageSelectionError as exc:
            raise HTTPException(status_code=400, detail=exc.code) from exc
        return StorageRef(name=storage_id)

    async def record_crawl_storage(self, crawl_id: str, ref: StorageRef) -> None:
        """Remember a crawl's bucket (first write wins)."""
        await self.sd_crawls.update_one(
            {"_id": crawl_id, "sdStorage": {"$exists": False}},
            {"$set": {"sdStorage": str(ref)}},
        )

    async def get_recorded_crawl_storage(self, crawl_id: str) -> StorageRef | None:
        """Bucket recorded by ``record_crawl_storage``, if any."""
        doc = await self.sd_crawls.find_one({"_id": crawl_id}, {"sdStorage": 1})
        if doc and doc.get("sdStorage"):
            return StorageRef(doc["sdStorage"])
        return None

    async def inc_storage_usage(
        self, ref: StorageRef, delta_bytes: int, delta_objects: int
    ) -> None:
        """Adjust registry usage for a stored or deleted file.

        Runs whatever the registry's load state, so files written before the
        first refresh of this process still count (a no-op for buckets not in
        the registry). The file operation has already happened, so a failure
        here is logged, not raised; the usage recount corrects it.
        """
        if ref.custom:
            return
        try:
            await self.registry.inc_used(ref.name, delta_bytes, delta_objects)
        # pylint: disable=broad-exception-caught
        except Exception:
            logger.exception(
                "sd_storage_usage_update_failed",
                storage_id=ref.name,
                delta_bytes=delta_bytes,
                delta_objects=delta_objects,
                unstructured_message=f"Could not update usage of storage {ref.name}",
            )

    def _sd_readable(self, storage_id: str) -> bool:
        """Registry bucket this process can sign from: loaded, not disabled,
        not failed."""
        backend = self.registry.get_cached_backend(storage_id)
        return (
            backend is not None
            and backend.status != StorageStatus.DISABLED
            and backend.health != StorageHealth.FAILED
            and self.registry.get_s3_storage(storage_id) is not None
        )

    def can_use_cached_url(self, ref: StorageRef, cached: dict) -> bool:
        """Ignore stale URLs signed during registry refresh or replica fallback.

        While the source is unavailable, re-check replica verification before
        each signature. Once it recovers, prefer its own URLs again.
        """
        return cached.get("storage", str(ref)) == str(ref) and (
            ref.custom or not self.registry.is_loaded() or self._sd_readable(ref.name)
        )

    async def sign_storage_refs(
        self, ref: StorageRef, filenames: list[str]
    ) -> dict[str, StorageRef]:
        """Star Dream (design 2.7): the bucket to sign each file from. Files in
        a failed or disabled bucket are signed from a verified copy in a
        readable replica bucket when there is one, else from their bucket."""
        out = {name: ref for name in filenames}
        if ref.custom or not self.registry.is_loaded() or self._sd_readable(ref.name):
            return out
        try:
            verified = await self.replicas.verified_for(filenames, exclude=ref.name)
        except Exception:
            logger.exception("sd_replica_lookup_failed", storage_id=ref.name)
            return out

        def rank(storage_id: str) -> tuple[int, str]:
            backend = self.registry.get_cached_backend(storage_id)
            return (-(backend.priority if backend else 0), storage_id)

        for name, storage_ids in verified.items():
            usable = sorted((s for s in storage_ids if self._sd_readable(s)), key=rank)
            if usable:
                out[name] = StorageRef(name=usable[0])
        return out

    async def get_presigned_urls_for_ref(
        self, org: Organization, ref: StorageRef, filenames: list[str]
    ) -> tuple[list[str], datetime]:
        """Bulk-sign files recorded in ``ref`` (same order as ``filenames``),
        using replicas for files whose bucket is down (design 2.7)."""
        sign_refs = await self.sign_storage_refs(ref, filenames)
        groups: dict[str, list[int]] = {}
        for index, name in enumerate(filenames):
            groups.setdefault(str(sign_refs[name]), []).append(index)

        urls = [""] * len(filenames)
        expire_at = dt_now() + self.signed_duration_delta
        for indexes in groups.values():
            sign_ref = sign_refs[filenames[indexes[0]]]
            s3storage = self.get_org_storage_by_ref(org, sign_ref)
            signed, expire_at = await self.get_presigned_urls_bulk(
                org,
                s3storage,
                [filenames[i] for i in indexes],
                storage_id=str(sign_ref),
            )
            for index, url in zip(indexes, signed):
                urls[index] = url
        return urls, expire_at

    async def schedule_moved_profile_delete(
        self, old_file: BaseFile, profile_id: UUID
    ) -> None:
        """Star Dream (1B): a profile was committed to another bucket. Delete
        the old object after deleteSourceAfterDays, once no queued or running
        crawl loads it. Never raises: the commit has already happened."""
        if old_file.storage.custom or not self.registry.is_loaded():
            return
        try:
            storage = (await self.sd_settings.get_system()).storage
            await self.pending_deletes.schedule(
                old_file.storage.name,
                old_file.filename,
                ref=FileRef("profiles", profile_id, "resource"),
                not_before=dt_now() + timedelta(days=storage.deleteSourceAfterDays),
                reason="profile_moved",
                size=old_file.size,
                profile_id=profile_id,
            )
        except Exception:
            logger.exception(
                "sd_profile_old_object_not_scheduled",
                storage_id=old_file.storage.name,
                unstructured_message=(
                    "Could not schedule deletion of an old profile object"
                ),
            )

    @asynccontextmanager
    async def _sd_writing(self, ref: StorageRef) -> AsyncIterator[None]:
        """Star Dream (1B): register an upload into a registry bucket so its
        record cannot be deleted meanwhile; HTTP 400 storage_unavailable
        while a delete of it is in progress."""
        if ref.custom or not self.registry.is_loaded():
            yield
            return
        entered = False
        try:
            async with self.inflight.writing(ref.name):
                entered = True
                yield
        except StorageSelectionError as exc:
            if entered:
                raise
            raise HTTPException(status_code=400, detail=exc.code) from exc

    async def schedule_org_prefix_cleanup(self, oid: UUID) -> None:
        """Star Dream (1B): after the org document is gone, the worker deletes
        ``<oid>/`` in every registry bucket. Never raises."""
        try:
            await self.org_cleanups.schedule(oid)
        except Exception:
            logger.exception("sd_org_cleanup_not_scheduled", oid=str(oid))

    async def sd_replication_enabled(self) -> bool:
        """Star Dream (1B): True once sd_0002 has run. The sd-worker then
        copies and deletes replicas, and upstream's rclone replica jobs are
        not created. Cached once True (versions never go down)."""
        if not self._sd_replication_enabled:
            version = await get_sd_version(self.registry.mdb)
            self._sd_replication_enabled = version >= ReplicaTakeover.version
        return self._sd_replication_enabled

    async def init_index(self):
        """init index for storages"""
        try:
            await self.presigned_urls.create_index(
                "signedAt", expireAfterSeconds=self.expire_at_duration_seconds
            )
        except pymongo.errors.OperationFailure:
            # create_index() fails if expire_at_duration_seconds has changed since
            # previous run
            # if so, just delete this index (as this collection is temporary anyway)
            # and recreate
            logger.info(
                "presigned_urls_index_recreating",
                unstructured_message="Recreating presigned_urls index",
            )
            await self.presigned_urls.drop_indexes()

            await self.presigned_urls.create_index(
                "signedAt", expireAfterSeconds=self.expire_at_duration_seconds
            )

    def _create_s3_storage(self, storage: dict[str, str]) -> S3Storage:
        """create S3Storage object"""
        endpoint_url = storage["endpoint_url"]
        bucket_name = storage.get("bucket_name")
        endpoint_no_bucket_url = endpoint_url
        if bucket_name:
            endpoint_url += bucket_name + "/"

        access_endpoint_url = storage.get("access_endpoint_url") or endpoint_url

        addressing_style = storage.get("access_addressing_style", "virtual")
        if access_endpoint_url == self.local_minio_access_path:
            addressing_style = "path"

        return S3Storage(
            access_key=storage["access_key"],
            secret_key=storage["secret_key"],
            region=storage.get("region", ""),
            endpoint_url=endpoint_url,
            endpoint_no_bucket_url=endpoint_no_bucket_url,
            access_endpoint_url=access_endpoint_url,
            access_addressing_style=addressing_style,
        )

    async def add_custom_storage(
        self, storagein: S3StorageIn, org: Organization
    ) -> dict:
        """Add new custom storage"""
        name = "!" + slug_from_name(storagein.name)

        if name in org.customStorages:
            raise HTTPException(status_code=400, detail="storage_already_exists")

        bucket_name = storagein.bucket
        endpoint_url = storagein.endpoint_url
        endpoint_no_bucket_url = endpoint_url
        if bucket_name:
            endpoint_url += bucket_name + "/"

        storage = S3Storage(
            access_key=storagein.access_key,
            secret_key=storagein.secret_key,
            region=storagein.region,
            endpoint_url=endpoint_url,
            endpoint_no_bucket_url=endpoint_no_bucket_url,
            access_endpoint_url=storagein.access_endpoint_url or storagein.endpoint_url,
            access_addressing_style=storagein.access_addressing_style,
        )

        try:
            await self.verify_storage_upload(storage, ".btrix-upload-verify")
        except:
            raise HTTPException(
                status_code=400,
                detail="Could not verify custom storage. Check credentials are valid?",
            )

        org.customStorages[name] = storage

        string_data = {
            "TYPE": "s3",
            "STORE_ENDPOINT_URL": storage.endpoint_url,
            "STORE_ENDPOINT_NO_BUCKET_URL": storage.endpoint_no_bucket_url,
            "STORE_ACCESS_KEY": storage.access_key,
            "STORE_SECRET_KEY": storage.secret_key,
        }

        await self.crawl_manager.add_org_storage(
            StorageRef(name=name, custom=True), string_data, str(org.id)
        )

        await self.org_ops.update_custom_storages(org)

        return {"added": True, "name": name}

    async def remove_custom_storage(
        self, name: str, org: Organization
    ) -> dict[str, bool]:
        """remove custom storage"""
        if org.storage and org.storage.custom and org.storage.name == name:
            raise HTTPException(status_code=400, detail="storage_in_use")

        for replica in org.storageReplicas:
            if replica.custom and replica.name == name:
                raise HTTPException(status_code=400, detail="storage_in_use")

        await self.crawl_manager.remove_org_storage(
            StorageRef(name=name, custom=True), str(org.id)
        )

        try:
            del org.customStorages[name]
        except:
            raise HTTPException(status_code=400, detail="no_such_storage")

        await self.org_ops.update_custom_storages(org)

        return {"deleted": True}

    async def update_storage_refs(
        self,
        storage_refs: OrgStorageRefs,
        org: Organization,
    ) -> dict[str, bool]:
        """update storage for org"""

        try:
            self.get_org_storage_by_ref(org, storage_refs.storage)

            for replica in storage_refs.storageReplicas:
                self.get_org_storage_by_ref(org, replica)

        except:
            raise HTTPException(status_code=400, detail="invalid_storage_ref")

        org.storage = storage_refs.storage
        org.storageReplicas = storage_refs.storageReplicas

        await self.org_ops.update_storage_refs(org)

        return {"updated": True}

    def get_available_storages(self, org: Organization) -> list[StorageRef]:
        """return a list of available default + custom storages"""
        refs: list[StorageRef] = []
        names = (
            [b.id for b in self.registry.cached_backends()]
            if self.registry.is_loaded()
            else list(self.default_storages)
        )
        for name in names:
            refs.append(StorageRef(name=name, custom=False))
        for name in org.customStorages:
            refs.append(StorageRef(name=name, custom=True))
        return refs

    def get_default_primary(self) -> StorageRef:
        """return default primary storageref"""
        if not self.default_primary:
            raise HTTPException(status_code=400, detail="no_primary_storage")
        return self.default_primary

    def get_default_replicas(self) -> list[StorageRef]:
        """return default replica storage locations"""
        return self.default_replicas

    def get_default_s3_storage(self, ref: StorageRef) -> S3Storage:
        """return s3storage object for default storage ref (not org specific)"""
        storage = self._lookup_default_storage(ref.name)
        if not storage:
            raise KeyError(f"Storage ref {ref.name} not found")
        return storage

    @asynccontextmanager
    async def get_s3_client(
        self, storage: S3Storage, for_presign=False
    ) -> AsyncIterator[tuple[AIOS3Client, str, str]]:
        """context manager for s3 client"""
        # parse bucket and key from standard endpoint_url
        endpoint_url = storage.endpoint_url

        if not endpoint_url.endswith("/"):
            endpoint_url += "/"

        parts = urlsplit(endpoint_url)
        bucket, key = parts.path[1:].split("/", 1)

        endpoint_url = parts.scheme + "://" + parts.netloc

        session = aiobotocore.session.get_session()

        config = AioConfig(
            request_checksum_calculation="WHEN_REQUIRED",
            response_checksum_validation="WHEN_REQUIRED",
        )

        if for_presign:
            # Otherwise custom endpoints get V2 links, which Garage refuses
            config.signature_version = "s3v4"
            if storage.access_endpoint_url != storage.endpoint_url:
                config.s3 = {"addressing_style": storage.access_addressing_style}

        async with session.create_client(
            "s3",
            region_name=storage.region or "us-east-1",
            endpoint_url=endpoint_url,
            aws_access_key_id=storage.access_key,
            aws_secret_access_key=storage.secret_key,
            config=config,
        ) as client:
            yield client, bucket, key

    async def verify_storage_upload(self, storage: S3Storage, filename: str) -> None:
        """Test credentials and storage endpoint by uploading an empty test file"""

        async with self.get_s3_client(storage) as (client, bucket, key):
            key += filename
            data = b""

            resp = await client.put_object(Bucket=bucket, Key=key, Body=data)
            assert resp["ResponseMetadata"]["HTTPStatusCode"] == 200

    def resolve_internal_access_path(self, path):
        """Resolve relative path for internal access to minio bucket"""
        if path.startswith("/"):
            return self.frontend_origin + path
        return path

    def resolve_relative_access_path(self, path: str, headers: dict | None = None):
        """Resolve relative path for internal access or external if headers provided"""
        if path.startswith("/"):
            if headers is None:
                return self.frontend_origin + path
            return get_origin(headers) + path
        return path

    def get_org_relative_path(
        self, org: Organization, ref: StorageRef, file_path: str
    ) -> str:
        """get relative path for file"""
        storage = self.get_org_storage_by_ref(org, ref)
        if file_path.startswith(storage.endpoint_url):
            return file_path[len(storage.endpoint_url) :]

        return file_path

    def get_org_primary_storage(self, org: Organization) -> S3Storage:
        """get org primary storage, from either defaults or org custom storage"""
        if not org.storage:
            raise KeyError("No primary storage configured for organization")
        return self.get_org_storage_by_ref(org, org.storage)

    def get_org_replicas_storage_refs(self, org: Organization) -> list[StorageRef]:
        """get org replicas storages, defaulting to default replicas if none found"""

        if org.storageReplicas:
            return org.storageReplicas
        return self.default_replicas

    def get_org_storage_by_ref(self, org: Organization, ref: StorageRef) -> S3Storage:
        """Get a storage object from StorageRef"""
        if not ref.custom:
            s3storage = self._lookup_default_storage(ref.name)
        elif not org.storage:
            raise KeyError(
                f"Referencing custom org storage: {ref.name}, but no custom storage found!"
            )
        else:
            s3storage = org.customStorages.get(ref.name)

        if not s3storage:
            raise KeyError(
                f"No {'custom' if ref.custom else 'default'} storage with name: {ref.name}"
            )

        return s3storage

    async def do_upload_single(
        self,
        org: Organization,
        filename: str,
        data,
        storage_ref: StorageRef | None = None,
    ) -> None:
        """do upload to specified key (in ``storage_ref``, default org primary)"""
        ref = storage_ref or org.storage
        if not ref:
            raise HTTPException(status_code=400, detail="storage_unavailable")
        s3storage = self.get_org_storage_by_ref(org, ref)

        size = len(data) if isinstance(data, (bytes, bytearray)) else None

        async with (
            self._sd_writing(ref),
            self.get_s3_client(s3storage) as (client, bucket, key),
        ):
            key += filename

            await client.put_object(Bucket=bucket, Key=key, Body=data)
            if size is None:
                # streamed body: ask the bucket; usage is best effort, the
                # upload itself has succeeded
                try:
                    head = await client.head_object(Bucket=bucket, Key=key)
                    size = int(head["ContentLength"])
                # pylint: disable=broad-exception-caught
                except Exception as exc:
                    logger.warning(
                        "sd_storage_usage_size_unknown",
                        storage=str(ref),
                        error=type(exc).__name__,
                    )

        if size is not None:
            await self.inc_storage_usage(ref, size, 1)

    # pylint: disable=too-many-arguments,too-many-locals
    async def do_upload_multipart(
        self,
        org: Organization,
        filename: str,
        file_: AsyncIterator,
        min_size: int,
        mime: str | None = None,
        storage_ref: StorageRef | None = None,
    ) -> bool:
        """do upload to specified key using multipart chunking"""
        ref = storage_ref or org.storage
        if not ref:
            raise HTTPException(status_code=400, detail="storage_unavailable")
        s3storage = self.get_org_storage_by_ref(org, ref)
        uploaded_bytes = 0

        async def get_next_chunk(file_, min_size) -> bytes:
            total = 0
            bufs = []

            async for chunk in file_:
                bufs.append(chunk)
                total += len(chunk)

                if total >= min_size:
                    break

            if len(bufs) == 1:
                return bufs[0]
            return b"".join(bufs)

        async with (
            self._sd_writing(ref),
            self.get_s3_client(s3storage) as (client, bucket, key),
        ):
            key += filename

            mup_resp = await client.create_multipart_upload(
                Bucket=bucket,
                Key=key,
                ContentType=mime or "",
            )

            upload_id = mup_resp["UploadId"]

            mp_logger = logger.bind(upload_id=upload_id, oid=org.id)

            parts = []
            part_number = 1

            try:
                while True:
                    chunk = await get_next_chunk(file_, min_size)

                    resp = await client.upload_part(
                        Bucket=bucket,
                        Body=chunk,
                        UploadId=upload_id,
                        PartNumber=part_number,
                        Key=key,
                    )

                    mp_logger.debug(
                        "multipart_part_added",
                        part_number=part_number,
                        chunk_size=len(chunk),
                        unstructured_message=f"part added: {part_number} {len(chunk)} {upload_id}",
                    )

                    part: CompletedPartTypeDef = {
                        "PartNumber": part_number,
                        "ETag": resp["ETag"],
                    }

                    parts.append(part)
                    uploaded_bytes += len(chunk)

                    part_number += 1

                    if len(chunk) < min_size:
                        break

                await client.complete_multipart_upload(
                    Bucket=bucket,
                    Key=key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                )

                mp_logger.info(
                    "multipart_upload_succeeded",
                    unstructured_message=f"Multipart upload succeeded: {upload_id}",
                )

                # never raises, so a usage update failure cannot abort the upload
                await self.inc_storage_usage(ref, uploaded_bytes, 1)

                return True
            # pylint: disable=broad-exception-caught
            except Exception:
                await client.abort_multipart_upload(
                    Bucket=bucket, Key=key, UploadId=upload_id
                )

                mp_logger.exception(
                    "multipart_upload_failed",
                    unstructured_message=f"Multipart upload failed: {upload_id}",
                )

                return False

    async def get_presigned_url(
        self, org: Organization, crawlfile: CrawlFile, force_update=False
    ) -> tuple[str, datetime]:
        """generate pre-signed url for crawl file"""

        res = None
        if not force_update:
            res = await self.presigned_urls.find_one({"_id": crawlfile.filename})
            if res and self.can_use_cached_url(crawlfile.storage, res):
                presigned = PresignedUrl.from_dict(res)
                return presigned.url, presigned.signedAt + self.signed_duration_delta

        # Star Dream: sign from a verified replica while the bucket is down
        sign_ref = (
            await self.sign_storage_refs(crawlfile.storage, [crawlfile.filename])
        )[crawlfile.filename]
        s3storage = self.get_org_storage_by_ref(org, sign_ref)

        async with self.get_s3_client(
            s3storage,
            for_presign=True,
        ) as (client, bucket, key):
            presigned_url = await client.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": key + crawlfile.filename},
                ExpiresIn=PRESIGN_DURATION_SECONDS,
            )

            host_endpoint_url = self.get_host_endpoint_url(s3storage, bucket, key)

        if host_endpoint_url:
            presigned_url = presigned_url.replace(
                host_endpoint_url, s3storage.access_endpoint_url
            )

        now = dt_now()

        presigned = PresignedUrl(
            id=crawlfile.filename, url=presigned_url, signedAt=dt_now(), oid=org.id
        )
        await self.presigned_urls.find_one_and_update(
            {"_id": crawlfile.filename},
            {
                "$set": {**presigned.to_dict(), "storage": str(sign_ref)},
            },
            upsert=True,
        )

        return presigned_url, now + self.signed_duration_delta

    def get_host_endpoint_url(
        self, s3storage: S3Storage, bucket: str, key: str
    ) -> str | None:
        """compute host endpoint for given storage for replacement for access"""
        if not s3storage.access_endpoint_url:
            return None

        if s3storage.access_endpoint_url == s3storage.endpoint_url:
            return None

        is_virtual = s3storage.access_addressing_style == "virtual"
        parts = urlsplit(s3storage.endpoint_url)
        host_endpoint_url = (
            f"{parts.scheme}://{bucket}.{parts.netloc}/{key}"
            if is_virtual
            else f"{parts.scheme}://{parts.netloc}/{bucket}/{key}"
        )
        return host_endpoint_url

    async def get_presigned_urls_bulk(
        self,
        org: Organization,
        s3storage: S3Storage,
        filenames: list[str],
        storage_id: str | None = None,
    ) -> tuple[list[str], datetime]:
        """generate pre-signed url for crawl file"""

        urls = []

        futures = []
        num_batch = self.presign_batch_size

        now = dt_now()

        async with self.get_s3_client(
            s3storage,
            for_presign=True,
        ) as (client, bucket, key):
            for filename in filenames:
                futures.append(
                    client.generate_presigned_url(
                        "get_object",
                        Params={"Bucket": bucket, "Key": key + filename},
                        ExpiresIn=PRESIGN_DURATION_SECONDS,
                    )
                )

            host_endpoint_url = self.get_host_endpoint_url(s3storage, bucket, key)

        for i in range(0, len(futures), num_batch):
            batch = futures[i : i + num_batch]
            results = await asyncio.gather(*batch)

            presigned_obj = []

            for presigned_url, filename in zip(results, filenames[i : i + num_batch]):
                if host_endpoint_url:
                    presigned_url = presigned_url.replace(
                        host_endpoint_url, s3storage.access_endpoint_url
                    )

                urls.append(presigned_url)

                presigned_doc = PresignedUrl(
                    id=filename, url=presigned_url, signedAt=now, oid=org.id
                ).to_dict()
                if storage_id:
                    # Star Dream: the bucket that signed it (design 2.7)
                    presigned_doc["storage"] = storage_id
                presigned_obj.append(presigned_doc)

            try:
                await self.presigned_urls.insert_many(presigned_obj, ordered=False)
            except pymongo.errors.BulkWriteError as bwe:
                for err in bwe.details.get("writeErrors", []):
                    # ignorable duplicate key errors
                    if err.get("code") != 11000:
                        raise

        return urls, now + self.signed_duration_delta

    async def delete_file_object(self, org: Organization, crawlfile: BaseFile) -> bool:
        """delete crawl file from storage."""
        deleted = await self._delete_file(org, crawlfile.filename, crawlfile.storage)
        if deleted:
            await self.inc_storage_usage(crawlfile.storage, -crawlfile.size, -1)
        return deleted

    async def _delete_file(
        self, org: Organization, filename: str, storage: StorageRef
    ) -> bool:
        """delete specified file from storage"""
        s3storage = self.get_org_storage_by_ref(org, storage)

        return await self._delete_file_from_storage(s3storage, filename)

    async def _delete_file_from_storage(self, s3storage: S3Storage, filename: str):
        """delete file from specified storage"""
        status_code = None

        async with self.get_s3_client(s3storage) as (client, bucket, key):
            key += filename
            response = await client.delete_object(Bucket=bucket, Key=key)
            status_code = response["ResponseMetadata"]["HTTPStatusCode"]

        return status_code == 204

    async def delete_file_from_default_storage(
        self, filename: str, ref: StorageRef | None = None, size: int = 0
    ) -> bool:
        """delete file from a default storage, if it exists: the file's own
        bucket (``ref``) when it is a default one, else the default primary.
        Star Dream: the file's usage is subtracted once it is deleted."""
        if ref is None:
            ref = self.default_primary
        elif ref.custom:
            # a custom bucket belonged to the (deleted) org and is out of reach
            return False
        if ref is None:
            return False

        s3storage = self._lookup_default_storage(ref.name)
        if not s3storage:
            return False

        deleted = await self._delete_file_from_storage(s3storage, filename)
        if deleted:
            await self.inc_storage_usage(ref, -size, -1)
        return deleted

    async def sync_stream_wacz_pages(
        self, wacz_files: list[CrawlFileOut], num_retries=5
    ) -> Iterator[dict[Any, Any]]:
        """Return stream of pages specified WACZ"""

        logger.debug(
            "sync_stream_wacz_pages",
            status="starting",
            num_wacz=len(wacz_files),
        )
        loop = asyncio.get_event_loop()

        resp = await loop.run_in_executor(
            None, self._sync_get_pages, wacz_files, num_retries
        )

        logger.debug(
            "sync_stream_wacz_pages",
            status="complete",
            num_wacz=len(wacz_files),
        )

        return resp

    async def sync_stream_wacz_logs(
        self,
        wacz_files: list[CrawlFileOut],
        log_levels: list[str],
        contexts: list[str],
    ) -> Iterator[bytes]:
        """Return filtered stream of logs from specified WACZs sorted by timestamp"""
        loop = asyncio.get_event_loop()

        resp = await loop.run_in_executor(
            None,
            self._sync_get_logs,
            wacz_files,
            log_levels,
            contexts,
        )

        return resp

    def _sync_get_logs(
        self,
        wacz_files: list[CrawlFileOut],
        log_levels: list[str],
        contexts: list[str],
    ) -> Iterator[bytes]:
        """Generate filtered stream of logs from specified WACZs sorted by timestamp"""

        # pylint: disable=too-many-function-args
        def stream_log_lines(
            log_zipinfo: ZipInfo, wacz_url: str, wacz_filename: str
        ) -> Iterator[dict]:
            """Pass lines as json objects"""
            filename = log_zipinfo.filename

            logger.debug(
                "wacz_log_fetching",
                filename=filename,
                wacz_filename=wacz_filename,
                log_levels=log_levels,
                contexts=contexts,
                unstructured_message=f"Fetching log {filename} from {wacz_filename}",
            )

            line_iter: Iterator[bytes] = self._sync_get_filestream(wacz_url, filename)
            for line in line_iter:
                yield _parse_json(line.decode("utf-8", errors="ignore"))

        def stream_json_lines(
            iterator: Iterable[dict], log_levels: list[str], contexts: list[str]
        ) -> Iterator[bytes]:
            """Yield parsed JSON dicts as JSON-lines bytes after filtering as necessary"""
            for line_dict in iterator:
                if log_levels and line_dict["logLevel"] not in log_levels:
                    continue
                if contexts and line_dict["context"] not in contexts:
                    continue
                json_str = json.dumps(line_dict, ensure_ascii=False) + "\n"
                yield json_str.encode("utf-8")

        def organize_based_on_instance_number(
            wacz_files: list[CrawlFileOut],
        ) -> list[list[CrawlFileOut]]:
            """Place wacz_files into their own list based on instance number"""
            wacz_files.sort(key=lambda file: file.name)
            waczs_groups: dict[str, list[CrawlFileOut]] = {}
            for file in wacz_files:
                instance_number = file.name[
                    file.name.rfind("-") + 1 : file.name.rfind(".")
                ]
                if instance_number in waczs_groups:
                    waczs_groups[instance_number].append(file)
                else:
                    waczs_groups[instance_number] = [file]
            return list(waczs_groups.values())

        log_generators: list[Iterator[dict]] = []

        waczs_groups = organize_based_on_instance_number(wacz_files)
        for instance_list in waczs_groups:
            wacz_log_streams: list[Iterator[dict]] = []

            for wacz_file in instance_list:
                wacz_url = self.resolve_internal_access_path(wacz_file.path)
                with RemoteZip(wacz_url) as remote_zip:
                    log_files: list[ZipInfo] = [
                        f
                        for f in remote_zip.infolist()
                        if f.filename.startswith("logs/") and not f.is_dir()
                    ]
                    log_files.sort(key=lambda log_zipinfo: log_zipinfo.filename)

                    for log_zipinfo in log_files:
                        wacz_log_streams.append(
                            stream_log_lines(log_zipinfo, wacz_url, wacz_file.name)
                        )

            log_generators.append(chain(*wacz_log_streams))

        heap_iter = heapq.merge(*log_generators, key=lambda entry: entry["timestamp"])

        return stream_json_lines(heap_iter, log_levels, contexts)

    def _sync_get_pages(
        self, wacz_files: list[CrawlFileOut], num_retries=5
    ) -> Iterator[dict[Any, Any]]:
        """Generate stream of page dicts from specified WACZs"""

        # pylint: disable=too-many-function-args
        def stream_page_lines(
            pagefile_zipinfo: ZipInfo,
            wacz_url: str,
            wacz_filename: str,
        ) -> Iterator[dict[Any, Any]]:
            """Pass lines as json objects"""
            filename = pagefile_zipinfo.filename

            logger.debug(
                "wacz_pages_fetching",
                filename=filename,
                wacz_filename=wacz_filename,
                wacz_url=wacz_url,
                unstructured_message=f"Fetching JSON lines from {filename} in {wacz_filename}",
            )

            line_iter: Iterator[bytes] = self._sync_get_filestream(wacz_url, filename)
            for line in line_iter:
                page_json = _parse_json(line.decode("utf-8", errors="ignore"))
                page_json["filename"] = os.path.basename(wacz_filename)
                if filename == "pages/pages.jsonl":
                    page_json["seed"] = True
                yield page_json

        count = 0
        total = len(wacz_files)

        for wacz_file in wacz_files:
            wacz_url = self.resolve_internal_access_path(wacz_file.path)

            retry = 0
            count += 1

            logger.debug(
                "wacz_processing",
                count=count,
                total=total,
                wacz_url=wacz_url,
                unstructured_message=f"  Processing {count} of {total} WACZ {wacz_url}",
            )

            while True:
                try:
                    with RemoteZip(wacz_url) as remote_zip:
                        page_files: list[ZipInfo] = [
                            f
                            for f in remote_zip.infolist()
                            if f.filename.startswith("pages/")
                            and f.filename.endswith(".jsonl")
                            and not f.is_dir()
                        ]
                        for pagefile_zipinfo in page_files:
                            yield from stream_page_lines(
                                pagefile_zipinfo,
                                wacz_url,
                                wacz_file.name,
                            )
                except Exception as exc:
                    msg = str(exc)
                    if retry < num_retries:
                        retry += 1
                        logger.warning(
                            "wacz_download_retrying",
                            retry=retry,
                            num_retries=num_retries,
                            error_msg=msg,
                            unstructured_message=f"Retrying, {retry} of {num_retries}, {msg}",
                        )
                        time.sleep(30)
                        continue

                    logger.error(
                        "wacz_download_max_retries",
                        error_msg=msg,
                        wacz_url=wacz_url,
                        unstructured_message=(
                            f"No more retries for error: {msg}, skipping {wacz_url}"
                        ),
                    )

                break

    def _sync_get_filestream(self, wacz_url: str, filename: str) -> Iterator[bytes]:
        """Return iterator of lines in remote file as bytes"""
        with RemoteZip(wacz_url) as remote_zip:
            with remote_zip.open(filename) as file_stream:
                yield from file_stream

    def _sync_dl(
        self,
        metadata: dict[str, str],
        all_files: list[CrawlFileOut],
        prefer_single_wacz: bool = False,
        max_retries=5,
    ) -> Iterator[bytes]:
        """generate streaming zip as sync"""

        def get_file(path: str) -> Iterator[bytes]:
            path = self.resolve_internal_access_path(path)
            bytes_read = 0
            retries = 0
            while retries < max_retries:
                headers = {"Range": f"bytes={bytes_read}-"} if bytes_read > 0 else None

                try:
                    with requests.get(
                        path, headers=headers, stream=True, timeout=30
                    ) as resp:
                        resp.raise_for_status()

                        for chunk in resp.iter_content(CHUNK_SIZE):
                            if chunk:
                                bytes_read += len(chunk)
                                yield chunk
                                retries = 0

                        # successfully streamed, done
                        return

                except Exception:
                    logger.exception(
                        "streaming_dl_error_retrying",
                        path=path,
                        bytes_read=bytes_read,
                        retry=retries + 1,
                        max_retries=max_retries,
                        unstructured_message=(
                            f"Streaming DL Error: {path}, Processed {bytes_read}"
                            f" - retrying ({retries + 1}/{max_retries})..."
                        ),
                    )
                    time.sleep(2)
                    retries += 1

            raise HTTPException(
                status_code=503, detail="download_failed_too_many_retries"
            )

        if len(all_files) == 1 and prefer_single_wacz:
            wacz_file = all_files[0]
            return get_file(wacz_file.path)

        datapackage = {
            "profile": "multi-wacz-package",
            "resources": [
                {
                    "name": file_.name,
                    "path": file_.name,
                    "hash": "sha256:" + file_.hash,
                    "bytes": file_.size,
                }
                for file_ in all_files
            ],
            "software": f"Browsertrix v{__version__}",
            **metadata,
        }
        datapackage_bytes = json.dumps(datapackage, indent=2).encode("utf-8")

        def get_datapackage() -> Iterable[bytes]:
            yield datapackage_bytes

        def member_files() -> Iterable[
            tuple[str, datetime, int, Method, Iterable[bytes]]
        ]:
            modified_at = datetime(year=1980, month=1, day=1)
            perms = 0o664
            for file_ in all_files:
                yield (
                    file_.name,
                    modified_at,
                    perms,
                    NO_COMPRESSION_64(file_.size, 0),
                    get_file(file_.path),
                )

            yield (
                "datapackage.json",
                modified_at,
                perms,
                NO_COMPRESSION_64(
                    len(datapackage_bytes), zlib.crc32(datapackage_bytes)
                ),
                get_datapackage(),
            )

        # stream_zip() is an Iterator but defined as an Iterable, can cast
        return cast(Iterator[bytes], stream_zip(member_files(), chunk_size=CHUNK_SIZE))

    async def download_streaming_wacz(
        self,
        metadata: dict[str, str],
        files: list[CrawlFileOut],
        prefer_single_wacz: bool = False,
    ) -> Iterator[bytes]:
        """return an iter for downloading a stream nested wacz file
        from list of files"""
        loop = asyncio.get_event_loop()

        resp = await loop.run_in_executor(
            None, self._sync_dl, metadata, files, prefer_single_wacz
        )

        return resp


# ============================================================================
def _parse_json(line) -> dict:
    """Parse JSON str into dict."""
    parsed_json: dict | None = None
    try:
        parsed_json = json.loads(line)
    except json.JSONDecodeError as err:
        logger.exception(
            "jsonl_decode_error",
            line=line,
            unstructured_message=f"Error decoding json-l line: {line}. Error: {err}",
        )
    return parsed_json or {}


# ============================================================================
def init_storages_api(
    org_ops: OrgOps,
    crawl_manager: CrawlManagerLike,
    app: APIRouter,
    mdb,
    user_dep: Callable[[str], AsyncGenerator[User, None]],
) -> StorageOps:
    """API for updating storage for an org"""

    storage_ops = StorageOps(org_ops, crawl_manager, mdb)

    if not org_ops.router:
        return storage_ops

    router = org_ops.router
    org_owner_dep = org_ops.org_owner_dep

    @router.get("/storage", tags=["organizations"], response_model=OrgStorageRefs)
    def get_storage_refs(
        org: Organization = Depends(org_owner_dep),
    ):
        """get storage refs for an org"""
        if not org.storage:
            raise HTTPException(status_code=400, detail="no_primary_storage")
        return OrgStorageRefs(storage=org.storage, storageReplicas=org.storageReplicas)

    @router.get("/allStorages", tags=["organizations"], response_model=list[StorageRef])
    def get_available_storages(org: Organization = Depends(org_owner_dep)):
        return storage_ops.get_available_storages(org)

    @router.post(
        "/clear-presigned-urls",
        tags=["organizations"],
        response_model=SuccessResponse,
    )
    async def clear_presigned_url(org: Organization = Depends(org_owner_dep)):
        await storage_ops.presigned_urls.delete_many({"oid": org.id})

        return {"success": True}

    @app.post(
        "/orgs/clear-presigned-urls",
        tags=["organizations"],
        response_model=SuccessResponse,
    )
    async def clear_all_presigned_urls(user: User = Depends(user_dep)):
        if not user.is_superuser:
            raise HTTPException(status_code=403, detail="Not Allowed")

        await storage_ops.presigned_urls.delete_many({})

        return {"success": True}

    # pylint: disable=unreachable, fixme
    # todo: enable when ready to support custom storage
    return storage_ops

    @router.post(
        "/customStorage", tags=["organizations"], response_model=AddedResponseName
    )
    async def add_custom_storage(
        storage: S3StorageIn, org: Organization = Depends(org_owner_dep)
    ):
        return await storage_ops.add_custom_storage(storage, org)

    @router.delete(
        "/customStorage/{name}", tags=["organizations"], response_model=DeletedResponse
    )
    async def remove_custom_storage(
        name: str, org: Organization = Depends(org_owner_dep)
    ):
        return await storage_ops.remove_custom_storage(name, org)

    @router.post("/storage", tags=["organizations"], response_model=UpdatedResponse)
    async def update_storage_refs(
        storage: OrgStorageRefs,
        org: Organization = Depends(org_owner_dep),
    ):
        return await storage_ops.update_storage_refs(storage, org)

    return storage_ops
