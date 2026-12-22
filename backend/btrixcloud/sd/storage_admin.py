"""Storage Management operations (design 2.12): validate, probe, save, sync."""

from collections.abc import Awaitable, Callable
from typing import Any

import structlog

from ..utils import dt_now
from .secrets import SecretDecryptError
from .settings import SettingsStore
from .ssrf import EndpointPolicy, Resolver
from .storage_health import HealthCheckOut, clear_presigned, record_health
from .storage_k8s import StorageSecretSync
from .storage_models import (
    LOCKED_FIELDS,
    HealthLogEntry,
    ProbeResult,
    StorageBackendIn,
    StorageBackendOut,
    StorageBackendUpdate,
    StorageStatus,
    StorageTestIn,
)
from .storage_probe import ProbeTarget, probe_storage
from .storage_registry import StorageRegistry, StorageRegistryError
from .storage_replicas import ReplicaStore

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

ProbeFn = Callable[..., Awaitable[ProbeResult]]


class StorageProbeFailed(Exception):
    """Connection test failed; ``result`` says which step and why."""

    def __init__(self, result: ProbeResult):
        super().__init__(result.error or "storage_test_failed")
        self.result = result


class StorageAdmin:
    """What the admin API does, kept apart from FastAPI for testing."""

    def __init__(
        self,
        registry: StorageRegistry,
        settings: SettingsStore,
        *,
        secret_sync: StorageSecretSync | None = None,
        probe: ProbeFn = probe_storage,
        resolver: Resolver | None = None,
    ):
        self.registry = registry
        self.settings = settings
        self.secret_sync = secret_sync
        self.probe = probe
        self.resolver = resolver

    async def _probe(self, target: ProbeTarget, write: bool) -> ProbeResult:
        policy = EndpointPolicy(await self.settings.storage_allowlist())
        return await self.probe(target, policy, write=write, resolver=self.resolver)

    async def _sync(self, storage_id: str) -> None:
        if not self.secret_sync:
            return
        backend = self.registry.get_cached_backend(storage_id)
        s3 = self.registry.get_s3_storage(storage_id)
        if not (backend and s3):
            return
        try:
            await self.secret_sync.ensure(backend, s3, force=True)
        # pylint: disable=broad-exception-caught
        except Exception as exc:
            # the record is saved: failing the request would make a retried
            # "create" add a duplicate. The 60 s sync loop and the check before
            # each crawl retry the Secret.
            logger.error(
                "sd_storage_secret_sync_failed",
                storage_id=storage_id,
                error=type(exc).__name__,
                unstructured_message=(
                    f"Saved storage {storage_id} but could not sync its crawler "
                    "Secret; it is retried automatically"
                ),
            )

    async def list(self) -> list[StorageBackendOut]:
        """All buckets with lock flags."""
        return [
            self.registry.to_out(b, await self.registry.is_locked(b.id))
            for b in await self.registry.list()
        ]

    async def test(self, data: StorageTestIn) -> ProbeResult:
        """Probe unsaved parameters (blank keys reuse a stored bucket's keys)."""
        access, secret = data.accessKey, data.secretKey
        if data.storageId and not (access and secret):
            stored_access, stored_secret = self.registry.decrypt_keys(
                await self.registry.get(data.storageId)
            )
            access = access or stored_access
            secret = secret or stored_secret
        if not access or not secret:
            raise StorageRegistryError("storage_keys_required")
        target = ProbeTarget(
            data.endpointUrl,
            data.bucket,
            data.prefix,
            data.region,
            access,
            secret,
            data.accessEndpointUrl,
        )
        return await self._probe(target, write=True)

    async def create(
        self, data: StorageBackendIn, actor: Any = None
    ) -> StorageBackendOut:
        """Probe (write), then store and sync the crawler Secret."""
        target = ProbeTarget(
            data.endpointUrl,
            data.bucket,
            data.prefix,
            data.region,
            data.accessKey,
            data.secretKey,
            data.accessEndpointUrl,
        )
        result = await self._probe(target, write=True)
        if not result.ok:
            raise StorageProbeFailed(result)
        backend = await self.registry.create(data, actor)
        await self._sync(backend.id)
        return self.registry.to_out(backend, locked=False)

    # pylint: disable-next=too-many-locals
    async def update(
        self, storage_id: str, data: StorageBackendUpdate, actor: Any = None
    ) -> StorageBackendOut:
        """Edit; re-probe when connection parameters change."""
        current = await self.registry.get(storage_id)
        changes = data.model_dump(exclude_unset=True)

        def new(field: str) -> Any:
            value = changes.get(field)
            return getattr(current, field) if value is None else value

        moving = any(new(f) != getattr(current, f) for f in LOCKED_FIELDS)
        if moving:
            if await self.registry.is_locked(storage_id):
                raise StorageRegistryError("storage_locked_field")
            if self.secret_sync and await self.secret_sync.jobs_using(storage_id):
                raise StorageRegistryError("storage_in_use")

        access_url = (
            changes["accessEndpointUrl"]
            if "accessEndpointUrl" in changes
            else current.accessEndpointUrl
        )
        access_moved = bool(access_url) and access_url != current.accessEndpointUrl

        reactivating = (
            new("status") == StorageStatus.ACTIVE
            and current.status != StorageStatus.ACTIVE
        )
        reconnect = (
            moving
            or access_moved
            or reactivating
            or bool(changes.get("accessKey"))
            or bool(changes.get("secretKey"))
            or new("region") != current.region
        )
        if reconnect:
            access, secret = self.registry.decrypt_keys(current)
            target = ProbeTarget(
                new("endpointUrl"),
                new("bucket"),
                new("prefix"),
                new("region"),
                changes.get("accessKey") or access,
                changes.get("secretKey") or secret,
                access_url,
            )
            result = await self._probe(
                target, write=new("status") == StorageStatus.ACTIVE
            )
            if not result.ok:
                raise StorageProbeFailed(result)

        backend = await self.registry.update(storage_id, data, actor)
        await self._sync(storage_id)
        signing_changed = reconnect or any(
            field in changes and changes[field] != getattr(current, field)
            for field in ("accessEndpointUrl", "accessAddressingStyle", "status")
        )
        if signing_changed:
            # cached signed URLs still carry the old keys or address
            await clear_presigned(self.registry.mdb, storage_id)
        return self.registry.to_out(backend, await self.registry.is_locked(storage_id))

    async def delete(self, storage_id: str, actor: Any = None) -> None:
        """Delete an unused bucket record and its crawler Secret."""
        await self.registry.ensure_deletable(storage_id)
        if self.secret_sync and await self.secret_sync.jobs_using(storage_id):
            raise StorageRegistryError("storage_in_use")
        # record first: once it is gone no new crawl can pick the bucket, and a
        # leftover Secret is harmless (removed again on the next delete attempt)
        await self.registry.delete(storage_id, actor)
        if self.secret_sync:
            try:
                await self.secret_sync.remove(storage_id)
            # pylint: disable=broad-exception-caught
            except Exception as exc:
                logger.warning(
                    "sd_storage_secret_remove_failed",
                    storage_id=storage_id,
                    error=type(exc).__name__,
                )

    async def recalculate(self, storage_id: str) -> StorageBackendOut:
        """Recount usage of all buckets, return this one."""
        await self.registry.get(storage_id)
        await self.registry.recount_usage()
        await ReplicaStore(self.registry.mdb).recount_bytes(self.registry.coll)
        backend = await self.registry.get(storage_id)
        return self.registry.to_out(backend, await self.registry.is_locked(storage_id))

    async def check_health(self, storage_id: str) -> HealthCheckOut:
        """Probe the bucket now and record the result (design 2.6): a write
        probe for active buckets, a read-only one for readonly buckets."""
        backend = await self.registry.get(storage_id)
        if backend.status == StorageStatus.DISABLED:
            raise StorageRegistryError("storage_disabled")
        try:
            access, secret = self.registry.decrypt_keys(backend)
        except SecretDecryptError:
            result = ProbeResult(ok=False, steps=[], error="decrypt_failed")
        else:
            target = ProbeTarget(
                backend.endpointUrl,
                backend.bucket,
                backend.prefix,
                backend.region,
                access,
                secret,
                access_endpoint_url=backend.accessEndpointUrl,
            )
            result = await self._probe(
                target, write=backend.status == StorageStatus.ACTIVE
            )
        await record_health(
            self.registry,
            storage_id,
            HealthLogEntry(
                at=dt_now(),
                ok=result.ok,
                ms=sum(step.ms for step in result.steps),
                error=result.error,
            ),
        )
        backend = await self.registry.get(storage_id)
        return HealthCheckOut(
            storage=self.registry.to_out(
                backend, await self.registry.is_locked(storage_id)
            ),
            probe=result,
        )
