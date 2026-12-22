"""Storage registry: buckets stored in ``sd_storage_backends`` (design 2.1-2.5).

Upstream code looks buckets up synchronously by name, so the registry keeps a
decrypted in-memory cache (``refresh``) that ``StorageOps`` reads. Writes go to
MongoDB and refresh the cache of this process; other processes pick changes up
within ``cache_ttl`` seconds through ``run_refresh_loop`` in ``StorageOps``.
"""

import asyncio
import builtins
import random
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

import structlog
import pymongo
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import ValidationError

from ..models import S3Storage
from ..utils import dt_now, slug_from_name
from .audit import AuditLog
from .file_catalog import MEDIA_FILES, ROOT_COLLECTIONS
from .secrets import SecretBox, SecretDecryptError, mask_secret
from .settings import SettingsStore
from .storage_inflight import DELETE_MARK_STALE, InflightWrites
from .storage_models import (
    LOCKED_FIELDS,
    OrgStoragePolicy,
    StorageBackend,
    StorageBackendIn,
    StorageBackendOut,
    StorageBackendUpdate,
    StorageRole,
    StorageStatus,
    validate_storage_id,
)
from .storage_select import (
    Purpose,
    RandomSource,
    StorageSelectionError,
    choose_stable,
    choose_weighted,
    is_writable,
)

logger: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

COLLECTION = "sd_storage_backends"
ORG_POLICY_FIELD = "sdStoragePolicy"

# same values as sd.migrations.VERSION_COLLECTION / VERSION_DOC_ID; repeated
# here because sd.migrations imports the migrations, which use this module
SD_VERSION_COLLECTION = "sd_version"
SD_VERSION_DOC_ID = "stardream"


def usage_delta(delta_bytes: int, delta_objects: int) -> dict[str, Any]:
    """MongoDB expressions shared by ordinary writes and guarded Agent cleanup."""

    def clamped(field: str, delta: int) -> dict[str, Any]:
        return {"$max": [0, {"$add": [{"$ifNull": [f"${field}", 0]}, delta]}]}

    return {
        "usedBytes": clamped("usedBytes", delta_bytes),
        "objectCount": clamped("objectCount", delta_objects),
    }


class StorageRegistryError(Exception):
    """Registry rule violated. ``code`` is the API error detail."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class ReencryptResult:
    """Outcome of ``StorageRegistry.reencrypt_all``.

    rewritten: records now sealed with the current key only.
    failed: records neither key decrypts (left as they are, logged).
    skipped: records changed by someone else while being rewritten (left as
    they are; run again to finish them).
    """

    rewritten: int = 0
    failed: int = 0
    skipped: int = 0


class StorageRegistry:  # pylint: disable=too-many-instance-attributes
    """CRUD, cache, lock rules, usage and selection for buckets."""

    # pylint: disable=too-many-arguments,too-many-public-methods
    def __init__(
        self,
        mdb: AsyncIOMotorDatabase,
        box: SecretBox,
        settings: SettingsStore,
        audit: AuditLog,
        *,
        local_minio_access_path: str | None = None,
        rng: RandomSource | None = None,
        cache_ttl: float = 10.0,
        protected_ids: Iterable[str] = (),
    ):
        self.mdb = mdb
        self.coll = mdb[COLLECTION]
        self.box = box
        self.settings = settings
        self.audit = audit
        self.local_minio_access_path = local_minio_access_path
        self.rng: RandomSource = rng or random.SystemRandom()
        self.cache_ttl = cache_ttl
        # buckets upstream code still names directly (Helm default primary and
        # default replicas); StorageOps sets these. They can never be deleted.
        self.protected_ids: set[str] = set(protected_ids)
        self._cache: dict[str, tuple[StorageBackend, S3Storage]] | None = None
        self._refreshed = False
        self._none_readable = False
        self._refresh_lock = asyncio.Lock()

    # ---- secrets -----------------------------------------------------------

    @staticmethod
    def _aad(storage_id: str, field: str) -> str:
        return f"storage/{storage_id}/{field}"

    def _encrypt_key(self, storage_id: str, field: str, value: str) -> str:
        return self.box.encrypt(value, self._aad(storage_id, field))

    def decrypt_keys(self, backend: StorageBackend) -> tuple[str, str]:
        """(access key, secret key) in plain text. Never return these from an API."""
        return (
            self.box.decrypt(backend.accessKeyEnc, self._aad(backend.id, "accessKey")),
            self.box.decrypt(backend.secretKeyEnc, self._aad(backend.id, "secretKey")),
        )

    def to_s3_storage(self, backend: StorageBackend) -> S3Storage:
        """Upstream S3Storage for this bucket (same shape as Helm storages)."""
        access_key, secret_key = self.decrypt_keys(backend)
        return self.build_s3_storage(backend, access_key, secret_key)

    def build_s3_storage(
        self, backend: StorageBackend, access_key: str, secret_key: str
    ) -> S3Storage:
        """``to_s3_storage`` with the keys given in plain text (the sd_0001
        import checks with it what the registry will serve)."""
        endpoint_url = backend.full_endpoint_url
        access_endpoint_url = backend.accessEndpointUrl or endpoint_url
        addressing = backend.accessAddressingStyle
        if (
            self.local_minio_access_path
            and access_endpoint_url == self.local_minio_access_path
        ):
            addressing = "path"
        return S3Storage(
            access_key=access_key,
            secret_key=secret_key,
            region=backend.region,
            endpoint_url=endpoint_url,
            endpoint_no_bucket_url=backend.endpointUrl,
            access_endpoint_url=access_endpoint_url,
            access_addressing_style=addressing,
        )

    def to_out(self, backend: StorageBackend, locked: bool) -> StorageBackendOut:
        """API view with masked keys."""
        try:
            access_key, secret_key = self.decrypt_keys(backend)
            access_masked, secret_masked = (
                mask_secret(access_key),
                mask_secret(secret_key),
            )
        except SecretDecryptError:
            access_masked = secret_masked = "(cannot decrypt)"
        return StorageBackendOut(
            **backend.model_dump(exclude={"accessKeyEnc", "secretKeyEnc", "createdBy"}),
            accessKeyMasked=access_masked,
            secretKeyMasked=secret_masked,
            locked=locked,
        )

    # ---- cache -------------------------------------------------------------

    @staticmethod
    def _parse(doc: dict[str, Any]) -> StorageBackend | None:
        """Record from a document, or None (logged) if the document is invalid.
        The log names the record and the error type only, never field values."""
        try:
            return StorageBackend.from_doc(doc)
        except ValidationError as exc:
            storage_id = str(doc.get("_id"))
            logger.error(
                "sd_storage_invalid_record",
                storage_id=storage_id,
                error=type(exc).__name__,
                fields=sorted({".".join(map(str, e["loc"])) for e in exc.errors()}),
                unstructured_message=(
                    f"Storage record {storage_id} is invalid and is ignored"
                ),
            )
            return None

    async def refresh(self) -> None:
        """Reload the decrypted cache from MongoDB.

        Records that fail validation or decryption are logged and left out;
        the others still load. The registry counts as initialised once any
        record exists (readable or not) or sd_0001 has run, so one bad record
        never sends lookups back to the Helm storages. If MongoDB fails this
        raises and the previous cache stays. Calls are serialised, so a slow
        earlier refresh cannot install its older snapshot over a newer one.
        """
        async with self._refresh_lock:
            cache: dict[str, tuple[StorageBackend, S3Storage]] = {}
            any_record = False
            async for doc in self.coll.find({}):
                any_record = True
                backend = self._parse(doc)
                if backend is None:
                    continue
                try:
                    cache[backend.id] = (backend, self.to_s3_storage(backend))
                except SecretDecryptError:
                    logger.error(
                        "sd_storage_decrypt_failed",
                        storage_id=backend.id,
                        unstructured_message=(
                            f"Cannot decrypt keys of storage {backend.id}: "
                            "wrong SD_SECRETS_KEY?"
                        ),
                    )
            initialised = any_record or bool(
                await self.mdb[SD_VERSION_COLLECTION].find_one(
                    {"_id": SD_VERSION_DOC_ID, "version": {"$gte": 1}}
                )
            )
            self._cache = cache if initialised else None
            self._refreshed = True
            self._none_readable = any_record and not cache
            if self._none_readable:
                logger.error(
                    "sd_storage_none_readable",
                    unstructured_message=(
                        "Storage records exist but none can be read: "
                        "SD_SECRETS_KEY (and SD_SECRETS_KEY_PREVIOUS) do not "
                        "open them. Not ready until a key that does is set."
                    ),
                )

    def has_refreshed(self) -> bool:
        """True once any ``refresh`` has completed without raising (stays True).
        Until then the registry state is unknown: neither registry nor Helm
        storages should be trusted for new writes."""
        return self._refreshed

    def none_readable(self) -> bool:
        """True when records exist but none could be loaded (wrong secrets
        key): the process must not report ready."""
        return self._none_readable

    def is_loaded(self) -> bool:
        """True once the registry is the source of truth (after sd_0001)."""
        return self._cache is not None

    def get_s3_storage(self, storage_id: str) -> S3Storage | None:
        """Cached S3Storage, or None."""
        if self._cache is None:
            return None
        entry = self._cache.get(storage_id)
        return entry[1] if entry else None

    def get_cached_backend(self, storage_id: str) -> StorageBackend | None:
        """Cached bucket record, or None."""
        if self._cache is None:
            return None
        entry = self._cache.get(storage_id)
        return entry[0] if entry else None

    def cached_backends(self) -> list[StorageBackend]:
        """All cached buckets."""
        return [entry[0] for entry in (self._cache or {}).values()]

    # ---- CRUD --------------------------------------------------------------

    async def list(self) -> list[StorageBackend]:
        """All buckets, highest priority first."""
        docs = (
            await self.coll.find({}).sort([("priority", -1), ("_id", 1)]).to_list(None)
        )
        return [StorageBackend.from_doc(doc) for doc in docs]

    async def get_optional(self, storage_id: str) -> StorageBackend | None:
        """Bucket or None."""
        doc = await self.coll.find_one({"_id": storage_id})
        return StorageBackend.from_doc(doc) if doc else None

    async def get(self, storage_id: str) -> StorageBackend:
        """Bucket or 404."""
        backend = await self.get_optional(storage_id)
        if not backend:
            raise StorageRegistryError("storage_not_found", 404)
        return backend

    async def new_id(self, name: str) -> str:
        """Unique id from the display name."""
        base = slug_from_name(name)[:40].strip("-") or "storage"
        if base.startswith("cs-"):  # upstream reserves cs- for custom storages
            base = "s-" + base
        candidate, number = base, 2
        while await self.coll.find_one({"_id": candidate}, {"_id": 1}):
            candidate = f"{base}-{number}"
            number += 1
        return candidate

    async def create(
        self,
        data: StorageBackendIn,
        actor: Any = None,
        *,
        storage_id: str | None = None,
        audit_action: str = "storage.create",
    ) -> StorageBackend:
        """Insert a bucket. Callers test the connection first."""
        storage_id = storage_id or await self.new_id(data.name)
        try:
            validate_storage_id(storage_id)
        except ValueError as exc:
            raise StorageRegistryError("storage_id_invalid") from exc

        now = dt_now()
        backend = StorageBackend(
            id=storage_id,
            name=data.name,
            provider=data.provider,
            endpointUrl=data.endpointUrl,
            bucket=data.bucket,
            prefix=data.prefix,
            region=data.region,
            accessEndpointUrl=data.accessEndpointUrl,
            accessAddressingStyle=data.accessAddressingStyle,
            accessKeyEnc=self._encrypt_key(storage_id, "accessKey", data.accessKey),
            secretKeyEnc=self._encrypt_key(storage_id, "secretKey", data.secretKey),
            role=data.role,
            status=data.status,
            quotaBytes=data.quotaBytes,
            priority=data.priority,
            weight=data.weight,
            created=now,
            modified=now,
            createdBy=str(actor.id) if getattr(actor, "id", None) else None,
        )
        try:
            await self.coll.insert_one(backend.to_doc())
        except pymongo.errors.DuplicateKeyError as exc:
            raise StorageRegistryError("storage_exists") from exc

        await self.audit.record(
            audit_action,
            storage_id,
            actor=actor,
            details={
                "name": data.name,
                "endpointUrl": data.endpointUrl,
                "bucket": data.bucket,
                "prefix": data.prefix,
                "role": data.role.value,
                "status": data.status.value,
            },
        )
        await self.refresh()
        return backend

    async def update(
        self, storage_id: str, data: StorageBackendUpdate, actor: Any = None
    ) -> StorageBackend:
        """Apply the given fields, following the lock rules (design 2.3)."""
        current = await self.get(storage_id)
        changes = data.model_dump(exclude_unset=True)
        access_key = changes.pop("accessKey", None)
        secret_key = changes.pop("secretKey", None)

        set_doc: dict[str, Any] = {}
        for field, value in changes.items():
            if value is None and field != "accessEndpointUrl":
                continue
            if value != getattr(current, field):
                set_doc[field] = value

        moved = [f for f in LOCKED_FIELDS if f in set_doc]
        if moved and await self.is_locked(storage_id):
            raise StorageRegistryError("storage_locked_field")

        if "role" in set_doc or "status" in set_doc:
            role = set_doc.get("role", current.role)
            status = set_doc.get("status", current.status)
            if (
                role != StorageRole.POOL or status != StorageStatus.ACTIVE
            ) and await self._pinned_org_exists(storage_id):
                # every crawl of that org would fail with storage_unavailable
                raise StorageRegistryError("storage_pinned_by_org")

        details = {k: str(v) if v is not None else None for k, v in set_doc.items()}
        if access_key:
            set_doc["accessKeyEnc"] = self._encrypt_key(
                storage_id, "accessKey", access_key
            )
            details["accessKey"] = "changed"
        if secret_key:
            set_doc["secretKeyEnc"] = self._encrypt_key(
                storage_id, "secretKey", secret_key
            )
            details["secretKey"] = "changed"
        if not set_doc:
            return current

        set_doc["modified"] = dt_now()
        await self.coll.update_one({"_id": storage_id}, {"$set": set_doc})
        await self.audit.record(
            "storage.update", storage_id, actor=actor, details=details
        )
        await self.refresh()
        return await self.get(storage_id)

    async def _used_by_org(self, storage_id: str) -> bool:
        """An org names the bucket as its (non-custom) ``storage`` or in
        ``storageReplicas``. Upstream reads these fields directly."""
        orgs = self.mdb["organizations"]
        not_custom = {"$ne": True}
        checks: list[dict[str, Any]] = [
            {"storage.name": storage_id, "storage.custom": not_custom},
            {
                "storageReplicas": {
                    "$elemMatch": {"name": storage_id, "custom": not_custom}
                }
            },
        ]
        for query in checks:
            if await orgs.find_one(query, {"_id": 1}):
                return True
        return False

    async def _pinned_org_exists(self, storage_id: str) -> bool:
        return bool(
            await self.mdb["organizations"].find_one(
                {
                    f"{ORG_POLICY_FIELD}.mode": "pinned",
                    f"{ORG_POLICY_FIELD}.storageId": storage_id,
                },
                {"_id": 1},
            )
        )

    async def is_locked(self, storage_id: str) -> bool:
        """Referenced by any file or replica (computed, never stored).

        Also True when an organization's non-custom ``storage`` or
        ``storageReplicas`` names the bucket: the dedupe index (rewritten in
        place, design 1A limits) and upstream replicas live there without
        being tracked as files, so moving the bucket would orphan them.
        """
        doc = await self.coll.find_one(
            {"_id": storage_id}, {"usedBytes": 1, "objectCount": 1, "replicaBytes": 1}
        )
        if doc and any(
            doc.get(k, 0) > 0 for k in ("usedBytes", "objectCount", "replicaBytes")
        ):
            return True
        if await self._used_by_org(storage_id):
            return True
        checks: list[tuple[str, dict[str, Any]]] = [
            ("crawls", {"files.storage.name": storage_id}),
            ("crawls", {"qa.files.storage.name": storage_id}),
            ("profiles", {"resource.storage.name": storage_id}),
            ("file_uploads", {"storage.name": storage_id}),
            (MEDIA_FILES, {"storage.name": storage_id}),
            (
                "sd_pending_deletes",
                {"storageId": storage_id, "ref.collection": MEDIA_FILES},
            ),
            ("collections", {"thumbnail.storage.name": storage_id}),
            ("collections", {"indexFile.storage.name": storage_id}),
            ("sd_file_replicas", {"storageId": storage_id}),
        ]
        for coll, query in checks:
            if await self.mdb[coll].find_one(query, {"_id": 1}):
                return True
        # finished QA runs: ``qaFinished`` is a dict keyed by QA run id
        finished_qa = self.mdb["crawls"].aggregate(
            [
                {"$match": {"qaFinished": {"$type": "object"}}},
                {"$project": {"runs": {"$objectToArray": "$qaFinished"}}},
                {"$match": {"runs.v.files.storage.name": storage_id}},
                {"$limit": 1},
            ]
        )
        async for _ in finished_qa:
            return True
        return False

    async def ensure_deletable(self, storage_id: str) -> None:
        """Raise unless the bucket exists, is not protected (Helm default
        primary/replicas), no org names it as storage or replica, it is
        unlocked and no org is pinned to it."""
        await self.get(storage_id)
        if storage_id in self.protected_ids:
            raise StorageRegistryError("storage_protected")
        # before is_locked, which also counts org references, for a clearer code
        if await self._used_by_org(storage_id):
            raise StorageRegistryError("storage_used_by_org")
        if await self.is_locked(storage_id):
            raise StorageRegistryError("storage_in_use")
        if await self._pinned_org_exists(storage_id):
            raise StorageRegistryError("storage_pinned_by_org")

    async def delete(self, storage_id: str, actor: Any = None) -> None:
        """Delete an unlocked bucket record (objects in the bucket are untouched).

        In two steps against uploads racing the delete (1B): mark the record
        ``deletingAt``, then refuse while an upload into the bucket is
        registered in ``sd_storage_inflight``. Uploads register first and
        read the mark second, so one side always sees the other.
        """
        await self.ensure_deletable(storage_id)
        now = dt_now()
        marked = await self.coll.update_one(
            {
                "_id": storage_id,
                "$or": [
                    {"deletingAt": None},
                    {"deletingAt": {"$lte": now - DELETE_MARK_STALE}},
                ],
            },
            {"$set": {"deletingAt": now}},
        )
        if not marked.modified_count:
            raise StorageRegistryError("storage_in_use")  # another delete runs
        try:
            if await InflightWrites(self.mdb, self.coll).busy(storage_id):
                raise StorageRegistryError("storage_in_use")
            # a file written just before the mark locks the bucket now
            await self.ensure_deletable(storage_id)
        except BaseException:
            await self.coll.update_one(
                {"_id": storage_id, "deletingAt": now}, {"$unset": {"deletingAt": ""}}
            )
            raise
        # A paused delete may have lost its mark to a newer attempt, or an
        # upload may now treat the old mark as expired.
        deleted = await self.coll.delete_one(
            {
                "_id": storage_id,
                "deletingAt": now,
                "$expr": {
                    "$gt": [
                        "$deletingAt",
                        {
                            "$subtract": [
                                "$$NOW",
                                int(DELETE_MARK_STALE.total_seconds() * 1000),
                            ]
                        },
                    ]
                },
            }
        )
        if not deleted.deleted_count:
            raise StorageRegistryError("storage_in_use")
        await self.audit.record("storage.delete", storage_id, actor=actor)
        await self.refresh()

    # ---- usage -------------------------------------------------------------

    async def inc_used(
        self, storage_id: str, delta_bytes: int, delta_objects: int
    ) -> None:
        """Adjust primary-file usage when a file is stored or deleted.

        Never goes below 0 (deletes of files counted before a recount, or
        counted twice, would otherwise make free space look larger than quota).
        """
        if not delta_bytes and not delta_objects:
            return

        await self.coll.update_one(
            {"_id": storage_id},
            [{"$set": usage_delta(delta_bytes, delta_objects)}],
        )

    async def compute_usage(self) -> dict[str, tuple[int, int]]:
        """(bytes, objects) per storage name from all file records."""
        totals: dict[str, list[int]] = {}

        async def add(coll: str, pipeline: list[dict[str, Any]]) -> None:
            async for row in self.mdb[coll].aggregate(pipeline):
                if not row["_id"]:
                    continue
                entry = totals.setdefault(row["_id"], [0, 0])
                entry[0] += int(row["bytes"])
                entry[1] += int(row["count"])

        def group(path: str) -> dict[str, Any]:
            return {
                "$group": {
                    "_id": f"${path}.storage.name",
                    "bytes": {"$sum": f"${path}.size"},
                    "count": {"$sum": 1},
                }
            }

        not_custom = {"$ne": True}
        await add(
            "crawls",
            [
                {"$unwind": "$files"},
                {"$match": {"files.storage.custom": not_custom}},
                group("files"),
            ],
        )
        await add(
            "crawls",
            [
                {"$unwind": "$qa.files"},
                {"$match": {"qa.files.storage.custom": not_custom}},
                group("qa.files"),
            ],
        )
        await add(
            "crawls",
            [
                {"$match": {"qaFinished": {"$type": "object"}}},
                {"$project": {"runs": {"$objectToArray": "$qaFinished"}}},
                {"$unwind": "$runs"},
                {"$unwind": "$runs.v.files"},
                {"$match": {"runs.v.files.storage.custom": not_custom}},
                group("runs.v.files"),
            ],
        )
        await add(
            "profiles",
            [
                {
                    "$match": {
                        "resource": {"$type": "object"},
                        "resource.storage.custom": not_custom,
                    }
                },
                group("resource"),
            ],
        )
        for collection in ROOT_COLLECTIONS:
            await add(
                collection,
                [
                    {"$match": {"storage.custom": not_custom}},
                    {
                        "$group": {
                            "_id": "$storage.name",
                            "bytes": {"$sum": "$size"},
                            "count": {"$sum": 1},
                        }
                    },
                ],
            )
        for field in ("thumbnail", "indexFile"):
            await add(
                "collections",
                [
                    {
                        "$match": {
                            field: {"$type": "object"},
                            f"{field}.storage.custom": not_custom,
                        }
                    },
                    group(field),
                ],
            )
        return {name: (value[0], value[1]) for name, value in totals.items()}

    async def recount_usage(self) -> dict[str, tuple[int, int]]:
        """Overwrite usedBytes/objectCount of every bucket from file records."""
        totals = await self.compute_usage()
        async for doc in self.coll.find({}, {"_id": 1}):
            used, count = totals.get(doc["_id"], (0, 0))
            await self.coll.update_one(
                {"_id": doc["_id"]},
                {
                    "$set": {
                        "usedBytes": used,
                        "objectCount": count,
                        "usageRecountedAt": dt_now(),
                    }
                },
            )
        return totals

    # ---- organisations and selection ----------------------------------------

    async def get_org_policy(self, oid: UUID) -> OrgStoragePolicy:
        """Org storage policy (pool when unset)."""
        doc = await self.mdb["organizations"].find_one(
            {"_id": oid}, {ORG_POLICY_FIELD: 1}
        )
        if not doc:
            raise StorageRegistryError("org_not_found", 404)
        raw = doc.get(ORG_POLICY_FIELD)
        return OrgStoragePolicy.model_validate(raw) if raw else OrgStoragePolicy()

    async def set_org_policy(
        self, oid: UUID, policy: OrgStoragePolicy, actor: Any = None
    ) -> OrgStoragePolicy:
        """Pin an org to an active pool bucket, or return it to the pool."""
        if policy.mode == "pinned" and policy.storageId:
            backend = await self.get(policy.storageId)
            if backend.role != StorageRole.POOL:
                raise StorageRegistryError("storage_not_pool")
            if backend.status != StorageStatus.ACTIVE:
                # every crawl of the org would fail with storage_unavailable
                raise StorageRegistryError("storage_not_writable")
        res = await self.mdb["organizations"].update_one(
            {"_id": oid}, {"$set": {ORG_POLICY_FIELD: policy.model_dump()}}
        )
        if not res.matched_count:
            raise StorageRegistryError("org_not_found", 404)
        await self.audit.record(
            "org.storage_policy", str(oid), actor=actor, details=policy.model_dump()
        )
        return policy

    async def _pool_backends(self) -> builtins.list[StorageBackend]:
        """Pool buckets in ``_id`` order, so the same random draw always picks
        the same bucket. Invalid records are skipped (and logged)."""
        cursor = self.coll.find({"role": StorageRole.POOL.value}).sort("_id", 1)
        backends = [self._parse(doc) for doc in await cursor.to_list(None)]
        return [b for b in backends if b is not None]

    async def _usable_pool(self) -> builtins.list[StorageBackend]:
        """Pool buckets (fresh from MongoDB, so usage and status are current)
        that this process can also open: present in the decrypted cache. A
        bucket added moments ago, or one whose keys do not decrypt, would
        otherwise be picked and then fail with KeyError at the first use."""
        if self._cache is None:
            await self.refresh()
        cached = self._cache or {}
        return [b for b in await self._pool_backends() if b.id in cached]

    async def _selection_context(
        self, oid: UUID
    ) -> tuple[builtins.list[StorageBackend], OrgStoragePolicy]:
        """(usable pool buckets, org policy). A pinned bucket that is not
        usable gets one cache refresh and a second look before giving up."""
        backends = await self._usable_pool()
        policy = await self.get_org_policy(oid)
        if policy.mode == "pinned" and not any(
            b.id == policy.storageId for b in backends
        ):
            await self.refresh()
            backends = await self._usable_pool()
        return backends, policy

    @staticmethod
    def _pinned(
        policy: OrgStoragePolicy,
        backends: builtins.list[StorageBackend],
        watermark: int,
    ) -> tuple[bool, str | None]:
        """(org is pinned, writable pinned id or None)."""
        if policy.mode != "pinned":
            return False, None
        pinned = next((b for b in backends if b.id == policy.storageId), None)
        if pinned and is_writable(pinned, "small", watermark):
            return True, pinned.id
        return True, None

    async def select_primary(self, oid: UUID, purpose: Purpose) -> str:
        """Bucket for a new crawl/upload/small file (design 2.4)."""
        storage = (await self.settings.get_system()).storage
        backends, policy = await self._selection_context(oid)
        is_pinned, pinned_id = self._pinned(
            policy, backends, storage.highWatermarkPercent
        )
        if pinned_id:
            return pinned_id
        if is_pinned and purpose != "small":
            raise StorageSelectionError("storage_unavailable")
        return choose_weighted(
            backends,
            purpose,
            high_watermark_percent=storage.highWatermarkPercent,
            nominal_unlimited_bytes=storage.nominalUnlimitedBytes,
            rng=self.rng,
        )

    async def select_stable(
        self, oid: UUID, purpose: Purpose, prefer: str | None = None
    ) -> str:
        """Deterministic choice, for files written in several steps (profiles)."""
        storage = (await self.settings.get_system()).storage
        backends, policy = await self._selection_context(oid)
        is_pinned, pinned_id = self._pinned(
            policy, backends, storage.highWatermarkPercent
        )
        if pinned_id:
            return pinned_id
        if is_pinned:
            raise StorageSelectionError("storage_unavailable")
        return choose_stable(
            backends,
            purpose,
            high_watermark_percent=storage.highWatermarkPercent,
            nominal_unlimited_bytes=storage.nominalUnlimitedBytes,
            prefer=prefer,
        )

    async def require_writable(self, storage_id: str) -> None:
        """For files that must go to one bucket (crawls that load a profile).
        A bucket this process has not loaded gets one refresh first."""
        storage = (await self.settings.get_system()).storage
        if self.get_cached_backend(storage_id) is None:
            await self.refresh()
        backend = await self.get_optional(storage_id)
        if (
            not backend
            or self.get_cached_backend(storage_id) is None
            or not is_writable(backend, "small", storage.highWatermarkPercent)
        ):
            raise StorageSelectionError("storage_unavailable")

    # ---- key rotation --------------------------------------------------------

    def _reencrypted_keys(self, storage_id: str, doc: dict[str, Any]) -> dict[str, str]:
        """New ciphertexts for the keys only the previous key opens; raises
        SecretDecryptError if neither key opens one."""
        updates: dict[str, str] = {}
        for field in ("accessKey", "secretKey"):
            # a missing or non-string value fails as "unknown secret format"
            token: str = doc.get(f"{field}Enc", "")
            aad = self._aad(storage_id, field)
            if self.box.needs_reencrypt(token, aad):
                updates[f"{field}Enc"] = self.box.encrypt(
                    self.box.decrypt(token, aad), aad
                )
        return updates

    async def reencrypt_all(self) -> ReencryptResult:
        """Re-encrypt keys still sealed with SD_SECRETS_KEY_PREVIOUS.

        A record neither key opens is logged, counted as failed and left as it
        is; the rest are still rewritten. A record is only overwritten if its
        sealed keys are unchanged since they were read, so a key an admin
        saves meanwhile is never replaced by the re-encrypted old one.
        """
        rewritten = failed = skipped = 0
        async for doc in self.coll.find({}, {"accessKeyEnc": 1, "secretKeyEnc": 1}):
            storage_id = str(doc["_id"])
            try:
                updates = self._reencrypted_keys(storage_id, doc)
            except SecretDecryptError:
                failed += 1
                logger.error(
                    "sd_storage_reencrypt_failed",
                    storage_id=storage_id,
                    unstructured_message=(
                        f"Cannot re-encrypt keys of storage {storage_id}: "
                        "neither SD_SECRETS_KEY nor SD_SECRETS_KEY_PREVIOUS opens them"
                    ),
                )
                continue
            if not updates:
                continue
            res = await self.coll.update_one(
                {
                    "_id": doc["_id"],
                    "accessKeyEnc": doc.get("accessKeyEnc"),
                    "secretKeyEnc": doc.get("secretKeyEnc"),
                },
                {"$set": updates},
            )
            if res.matched_count:
                rewritten += 1
            else:
                skipped += 1

        result = ReencryptResult(rewritten=rewritten, failed=failed, skipped=skipped)
        if rewritten or failed or skipped:
            await self.audit.record(
                "secrets.reencrypt", COLLECTION, details=asdict(result)
            )
        if rewritten:
            await self.refresh()
        return result
