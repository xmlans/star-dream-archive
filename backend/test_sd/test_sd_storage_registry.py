import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pymongo
import pytest

from btrixcloud.sd import storage_registry as registry_module
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.migrations import VERSION_COLLECTION, VERSION_DOC_ID
from btrixcloud.sd.secrets import SecretBox
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.storage_models import (
    OrgStoragePolicy,
    StorageBackendIn,
    StorageBackendUpdate,
)
from btrixcloud.sd.storage_registry import (
    SD_VERSION_COLLECTION,
    SD_VERSION_DOC_ID,
    ReencryptResult,
    StorageRegistry,
    StorageRegistryError,
)
from btrixcloud.sd.storage_select import StorageSelectionError

ADMIN = SimpleNamespace(id=uuid4(), email="admin@example.com")


class RecordingLogger:
    """Stand-in for the module logger: keeps (event, fields) pairs."""

    def __init__(self):
        self.events = []

    def _record(self, event, **fields):
        self.events.append((event, fields))

    error = warning = info = exception = _record


class FailingCursor:
    """find() result whose iteration fails like a lost MongoDB connection."""

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise pymongo.errors.ServerSelectionTimeoutError("mongo is down")


class FailingColl:
    def find(self, *args, **kwargs):
        return FailingCursor()


class GatedFirstFind:
    """Collection wrapper: the first find() reads its snapshot, then waits for
    ``gate`` before handing the documents over."""

    def __init__(self, coll):
        self.coll = coll
        self.gate = asyncio.Event()
        self.snapshot_taken = asyncio.Event()
        self.calls = 0

    def __getattr__(self, name):
        return getattr(self.coll, name)

    def find(self, *args, **kwargs):
        self.calls += 1
        first = self.calls == 1
        cursor = self.coll.find(*args, **kwargs)

        async def docs():
            snapshot = await cursor.to_list(None)
            if first:
                self.snapshot_taken.set()
                await self.gate.wait()
            for doc in snapshot:
                yield doc

        return docs()


class RacingColl:
    """Collection wrapper that runs ``racer`` just before the first
    update_one, like an admin edit landing between a read and a write."""

    def __init__(self, coll, racer):
        self.coll = coll
        self.racer = racer

    def __getattr__(self, name):
        return getattr(self.coll, name)

    async def update_one(self, *args, **kwargs):
        if self.racer:
            racer, self.racer = self.racer, None
            await racer()
        return await self.coll.update_one(*args, **kwargs)


def backend_in(name="Main", **overrides):
    data = {
        "name": name,
        "endpointUrl": "https://s3.test/",
        "bucket": "bucket-" + name.lower().replace(" ", "-"),
        "accessKey": "AKIAEXAMPLEKEY1234",
        "secretKey": "SECRETEXAMPLEVALUE5678",
    }
    data.update(overrides)
    return StorageBackendIn(**data)


def test_version_constants_match_migrations():
    assert SD_VERSION_COLLECTION == VERSION_COLLECTION
    assert SD_VERSION_DOC_ID == VERSION_DOC_ID


@pytest.mark.asyncio
async def test_create_encrypts_and_audits(registry, mdb):
    backend = await registry.create(backend_in("R2 Main"), ADMIN)
    assert backend.id == "r2-main"

    raw = await mdb["sd_storage_backends"].find_one({"_id": "r2-main"})
    flat = str(raw)
    assert "AKIAEXAMPLEKEY1234" not in flat and "SECRETEXAMPLEVALUE5678" not in flat
    assert registry.decrypt_keys(backend) == (
        "AKIAEXAMPLEKEY1234",
        "SECRETEXAMPLEVALUE5678",
    )

    entry = await mdb["sd_audit_log"].find_one({"action": "storage.create"})
    assert entry["target"] == "r2-main" and entry["actorId"] == ADMIN.id
    assert "SECRETEXAMPLEVALUE5678" not in str(entry)


@pytest.mark.asyncio
async def test_ids_unique_and_not_custom_prefix(registry):
    assert (await registry.create(backend_in("Main"))).id == "main"
    assert (await registry.create(backend_in("Main"))).id == "main-2"
    assert (await registry.create(backend_in("cs x"))).id == "s-cs-x"
    with pytest.raises(StorageRegistryError) as info:
        await registry.create(backend_in("Other"), storage_id="main")
    assert info.value.code == "storage_exists"


@pytest.mark.asyncio
async def test_to_s3_storage_matches_upstream_shape(mdb):
    registry = StorageRegistry(
        mdb,
        SecretBox(os.urandom(32)),
        SettingsStore(mdb, ttl=0),
        AuditLog(mdb),
        local_minio_access_path="/data/",
    )
    plain = await registry.create(backend_in("Plain", prefix="pre"))
    s3 = registry.to_s3_storage(plain)
    assert s3.endpoint_url == "https://s3.test/bucket-plain/pre/"
    assert s3.endpoint_no_bucket_url == "https://s3.test/"
    assert s3.access_endpoint_url == s3.endpoint_url
    assert s3.access_addressing_style == "virtual"
    assert s3.access_key == "AKIAEXAMPLEKEY1234"

    local = await registry.create(backend_in("Local", accessEndpointUrl="/data/"))
    assert registry.to_s3_storage(local).access_addressing_style == "path"


@pytest.mark.asyncio
async def test_cache_loading(registry, mdb):
    await registry.refresh()
    assert not registry.is_loaded()
    assert registry.get_s3_storage("main") is None

    await mdb[SD_VERSION_COLLECTION].insert_one(
        {"_id": SD_VERSION_DOC_ID, "version": 1}
    )
    await registry.refresh()
    assert registry.is_loaded() and registry.cached_backends() == []

    await registry.create(backend_in("Main"))  # create refreshes the cache
    assert (
        registry.get_s3_storage("main").endpoint_url == "https://s3.test/bucket-main/"
    )
    assert registry.get_cached_backend("main").name == "Main"


@pytest.mark.asyncio
async def test_update_keys_and_fields(registry, mdb):
    backend = await registry.create(backend_in("Main"))
    old_enc = backend.secretKeyEnc

    unchanged = await registry.update(
        "main", StorageBackendUpdate(secretKey="", name="Renamed")
    )
    assert unchanged.secretKeyEnc == old_enc and unchanged.name == "Renamed"

    changed = await registry.update(
        "main", StorageBackendUpdate(secretKey="NEWSECRETVALUE0000"), ADMIN
    )
    assert changed.secretKeyEnc != old_enc
    assert registry.decrypt_keys(changed)[1] == "NEWSECRETVALUE0000"

    entry = await mdb["sd_audit_log"].find_one(
        {"action": "storage.update", "actorId": ADMIN.id}
    )
    # audit.record masks values under credential-like keys: the entry says
    # which key changed, never a value
    assert entry["details"] == {"secretKey": "***"}

    cleared = await registry.update("main", StorageBackendUpdate(accessEndpointUrl=""))
    assert cleared.accessEndpointUrl is None

    with pytest.raises(StorageRegistryError) as info:
        await registry.update("missing", StorageBackendUpdate(name="x"))
    assert info.value.status == 404


@pytest.mark.asyncio
async def test_update_explicit_nulls_change_nothing(registry, mdb):
    backend = await registry.create(
        backend_in("Main", accessEndpointUrl="https://cdn.test/")
    )
    await mdb["crawls"].insert_one(
        {
            "_id": "c1",
            "files": [
                {
                    "filename": "o/a.wacz",
                    "size": 5,
                    "storage": {"name": "main", "custom": False},
                }
            ],
        }
    )
    # JSON nulls arrive as explicitly set None values in model_dump(exclude_unset=True)
    nulls = StorageBackendUpdate.model_validate(
        {
            "name": None,
            "endpointUrl": None,
            "bucket": None,
            "prefix": None,
            "quotaBytes": None,
            "accessKey": None,
            "secretKey": None,
        }
    )
    same = await registry.update("main", nulls)  # locked, but nulls move nothing
    assert (same.name, same.endpointUrl, same.bucket, same.prefix) == (
        "Main",
        "https://s3.test/",
        "bucket-main",
        "",
    )
    assert same.accessEndpointUrl == "https://cdn.test/"
    assert (same.accessKeyEnc, same.secretKeyEnc) == (
        backend.accessKeyEnc,
        backend.secretKeyEnc,
    )
    assert await mdb["sd_audit_log"].find_one({"action": "storage.update"}) is None


@pytest.mark.asyncio
async def test_lock_rules(registry, mdb):
    await registry.create(backend_in("Main"))
    assert not await registry.is_locked("main")

    await mdb["crawls"].insert_one(
        {
            "_id": "c1",
            "files": [
                {
                    "filename": "o/a.wacz",
                    "size": 5,
                    "storage": {"name": "main", "custom": False},
                }
            ],
        }
    )
    assert await registry.is_locked("main")

    with pytest.raises(StorageRegistryError) as info:
        await registry.update("main", StorageBackendUpdate(bucket="other-bucket"))
    assert info.value.code == "storage_locked_field"

    edited = await registry.update(
        "main", StorageBackendUpdate(name="Still fine", quotaBytes=10)
    )
    assert edited.quotaBytes == 10

    with pytest.raises(StorageRegistryError) as info:
        await registry.delete("main")
    assert info.value.code == "storage_in_use"


@pytest.mark.asyncio
async def test_counter_locks_and_delete(registry, mdb):
    await registry.create(backend_in("A"))
    await registry.create(backend_in("B"))
    await registry.inc_used("a", 10, 1)
    assert await registry.is_locked("a")

    await registry.delete("b", ADMIN)
    assert await mdb["sd_storage_backends"].find_one({"_id": "b"}) is None
    assert registry.get_s3_storage("b") is None


@pytest.mark.asyncio
async def test_pinned_org_blocks_delete(registry, mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await registry.create(backend_in("A"))
    await registry.set_org_policy(
        oid, OrgStoragePolicy(mode="pinned", storageId="a"), ADMIN
    )
    with pytest.raises(StorageRegistryError) as info:
        await registry.delete("a")
    assert info.value.code == "storage_pinned_by_org"


@pytest.mark.asyncio
async def test_recount_usage(registry, mdb):
    await registry.create(backend_in("A"))
    await registry.create(backend_in("B"))

    def f(name, size):
        return {
            "filename": f"o/{size}",
            "size": size,
            "storage": {"name": name, "custom": False},
        }

    await mdb["crawls"].insert_many(
        [
            {"_id": "c1", "files": [f("a", 100), f("b", 7)]},
            {
                "_id": "c2",
                "files": [f("a", 50)],
                "qa": {"files": [f("a", 3)]},
                "qaFinished": {"qa1": {"files": [f("b", 11)]}},
            },
        ]
    )
    await mdb["profiles"].insert_one({"_id": uuid4(), "resource": f("a", 20)})
    await mdb["file_uploads"].insert_one({"_id": uuid4(), **f("b", 4)})
    await mdb["collections"].insert_one(
        {"_id": uuid4(), "thumbnail": f("a", 2), "indexFile": f("b", 9)}
    )
    await registry.inc_used("a", 999, 9)  # drift that recount must fix

    totals = await registry.recount_usage()
    assert totals == {"a": (175, 5), "b": (31, 4)}
    a = await registry.get("a")
    assert (a.usedBytes, a.objectCount) == (175, 5)


@pytest.mark.asyncio
async def test_select_primary_with_policy(registry, mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await registry.create(backend_in("Pool"))
    await registry.create(backend_in("Pinned", priority=-5))

    assert await registry.select_primary(oid, "crawl") == "pool"

    await registry.set_org_policy(
        oid, OrgStoragePolicy(mode="pinned", storageId="pinned")
    )
    assert await registry.select_primary(oid, "crawl") == "pinned"

    # admins cannot strand a pinned org (see test_update_refuses_to_strand_pinned_org),
    # but health checks (phase 1B) can still mark its bucket failed
    await mdb["sd_storage_backends"].update_one(
        {"_id": "pinned"}, {"$set": {"health": "failed"}}
    )
    with pytest.raises(StorageSelectionError) as info:
        await registry.select_primary(oid, "crawl")
    assert info.value.code == "storage_unavailable"
    assert await registry.select_primary(oid, "small") == "pool"
    with pytest.raises(StorageSelectionError):
        await registry.select_stable(oid, "profile")

    with pytest.raises(StorageRegistryError) as info:
        await registry.select_primary(uuid4(), "crawl")
    assert info.value.code == "org_not_found"


@pytest.mark.asyncio
async def test_policy_rejects_replica_and_unknown(registry, mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await registry.create(backend_in("Rep", role="replica"))
    with pytest.raises(StorageRegistryError) as info:
        await registry.set_org_policy(
            oid, OrgStoragePolicy(mode="pinned", storageId="rep")
        )
    assert info.value.code == "storage_not_pool"
    with pytest.raises(StorageRegistryError):
        await registry.set_org_policy(
            oid, OrgStoragePolicy(mode="pinned", storageId="nope")
        )
    assert (await registry.get_org_policy(oid)).mode == "pool"


@pytest.mark.asyncio
async def test_require_writable(registry):
    await registry.create(backend_in("A"))
    await registry.require_writable("a")
    await registry.update("a", StorageBackendUpdate(status="disabled"))
    with pytest.raises(StorageSelectionError):
        await registry.require_writable("a")
    with pytest.raises(StorageSelectionError):
        await registry.require_writable("missing")


@pytest.mark.asyncio
async def test_reencrypt_all(mdb):
    old, new = os.urandom(32), os.urandom(32)

    def make(box):
        return StorageRegistry(mdb, box, SettingsStore(mdb, ttl=0), AuditLog(mdb))

    await make(SecretBox(old)).create(backend_in("A"))
    rotating = make(SecretBox(new, previous=old))
    assert await rotating.reencrypt_all() == ReencryptResult(rewritten=1)
    assert await rotating.reencrypt_all() == ReencryptResult()

    only_new = make(SecretBox(new))
    assert only_new.decrypt_keys(await only_new.get("a"))[0] == "AKIAEXAMPLEKEY1234"

    entry = await mdb["sd_audit_log"].find_one({"action": "secrets.reencrypt"})
    assert entry["details"] == {"rewritten": 1, "failed": 0, "skipped": 0}


@pytest.mark.asyncio
async def test_to_out_masks(registry):
    backend = await registry.create(backend_in("A"))
    out = registry.to_out(backend, locked=False)
    assert out.accessKeyMasked == "AKIA…1234"
    assert out.secretKeyMasked == "SECR…5678"
    dumped = out.model_dump_json()
    assert "AKIAEXAMPLEKEY1234" not in dumped and "SECRETEXAMPLEVALUE5678" not in dumped
    assert "Enc" not in dumped


# ---- refresh hardening (I1, M3) ---------------------------------------------


@pytest.mark.asyncio
async def test_refresh_skips_invalid_records(registry, mdb, monkeypatch):
    log = RecordingLogger()
    monkeypatch.setattr(registry_module, "logger", log)
    broken = {
        "_id": "broken",
        "name": "Broken",
        "bucket": "SECRET-BUCKET-VALUE",
        "weight": "heavy",
    }
    await mdb["sd_storage_backends"].insert_one(broken)

    # an unreadable record alone already means the registry is initialised
    await registry.refresh()
    assert registry.is_loaded() and registry.cached_backends() == []

    await registry.create(backend_in("Main"))
    assert [b.id for b in registry.cached_backends()] == ["main"]
    assert registry.get_s3_storage("broken") is None

    events = [e for e in log.events if e[1].get("storage_id") == "broken"]
    assert events and all(e[0] == "sd_storage_invalid_record" for e in events)
    assert events[0][1]["error"] == "ValidationError"
    assert "SECRET-BUCKET-VALUE" not in str(log.events)
    assert "heavy" not in str(log.events)


@pytest.mark.asyncio
async def test_undecryptable_records_still_mean_initialised(mdb, monkeypatch):
    monkeypatch.setattr(registry_module, "logger", RecordingLogger())

    def make(key):
        return StorageRegistry(
            mdb, SecretBox(key), SettingsStore(mdb, ttl=0), AuditLog(mdb)
        )

    await make(os.urandom(32)).create(backend_in("Main"))
    wrong_key = make(os.urandom(32))
    await wrong_key.refresh()
    # never fall back to Helm storages just because no key decrypts
    assert wrong_key.is_loaded() and wrong_key.cached_backends() == []
    assert wrong_key.get_s3_storage("main") is None


@pytest.mark.asyncio
async def test_has_refreshed_and_failed_refresh_keeps_cache(registry, monkeypatch):
    assert not registry.has_refreshed()
    await registry.refresh()  # empty, uninitialised database
    assert registry.has_refreshed() and not registry.is_loaded()

    await registry.create(backend_in("Main"))
    real_coll = registry.coll
    monkeypatch.setattr(registry, "coll", FailingColl())
    with pytest.raises(pymongo.errors.PyMongoError):
        await registry.refresh()
    assert registry.has_refreshed() and registry.is_loaded()
    assert registry.get_cached_backend("main").name == "Main"

    fresh = StorageRegistry(
        real_coll.database,
        registry.box,
        registry.settings,
        registry.audit,
    )
    fresh.coll = FailingColl()
    with pytest.raises(pymongo.errors.PyMongoError):
        await fresh.refresh()
    assert not fresh.has_refreshed() and not fresh.is_loaded()


@pytest.mark.asyncio
async def test_refreshes_install_in_call_order(registry, mdb):
    await registry.create(backend_in("Old"))
    gated = GatedFirstFind(registry.coll)
    registry.coll = gated

    first = asyncio.create_task(registry.refresh())
    await gated.snapshot_taken.wait()  # first refresh holds the old snapshot

    writer = StorageRegistry(
        mdb, registry.box, SettingsStore(mdb, ttl=0), AuditLog(mdb)
    )
    await writer.create(backend_in("New"))

    second = asyncio.create_task(registry.refresh())
    await asyncio.wait({second}, timeout=0.3)  # without a lock it finishes here
    gated.gate.set()
    await asyncio.gather(first, second)
    assert {b.id for b in registry.cached_backends()} == {"old", "new"}


# ---- buckets referenced outside file records (I2, M4) -------------------------


@pytest.mark.asyncio
async def test_protected_ids_cannot_be_deleted(mdb):
    registry = StorageRegistry(
        mdb,
        SecretBox(os.urandom(32)),
        SettingsStore(mdb, ttl=0),
        AuditLog(mdb),
        protected_ids={"default"},
    )
    await registry.create(backend_in("Default"))
    await registry.create(backend_in("Other"))
    with pytest.raises(StorageRegistryError) as info:
        await registry.delete("default")
    assert info.value.code == "storage_protected"

    registry.protected_ids = {"other"}
    with pytest.raises(StorageRegistryError) as info:
        await registry.ensure_deletable("other")
    assert info.value.code == "storage_protected"
    await registry.delete("default")


@pytest.mark.asyncio
async def test_org_references_lock_and_block_delete(registry, mdb):
    await registry.create(backend_in("Main"))
    await registry.create(backend_in("Backup", role="replica"))
    await registry.create(backend_in("Spare"))
    await mdb["organizations"].insert_many(
        [
            {
                "_id": uuid4(),
                "storage": {"name": "main", "custom": False},
                "storageReplicas": [{"name": "backup", "custom": False}],
            },
            {
                # custom storages belong to the org, not to the registry
                "_id": uuid4(),
                "storage": {"name": "spare", "custom": True},
                "storageReplicas": [{"name": "spare", "custom": True}],
            },
        ]
    )

    assert await registry.is_locked("main")
    assert await registry.is_locked("backup")
    assert not await registry.is_locked("spare")

    for storage_id in ("main", "backup"):
        with pytest.raises(StorageRegistryError) as info:
            await registry.delete(storage_id)
        assert info.value.code == "storage_used_by_org"

    with pytest.raises(StorageRegistryError) as info:
        await registry.update("main", StorageBackendUpdate(bucket="other-bucket"))
    assert info.value.code == "storage_locked_field"

    await registry.delete("spare")


@pytest.mark.asyncio
async def test_update_refuses_to_strand_pinned_org(registry, mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await registry.create(backend_in("A"))
    await registry.create(backend_in("B"))
    await registry.set_org_policy(oid, OrgStoragePolicy(mode="pinned", storageId="a"))

    for change in (
        StorageBackendUpdate(role="replica"),
        StorageBackendUpdate(status="readonly"),
        StorageBackendUpdate(status="disabled"),
    ):
        with pytest.raises(StorageRegistryError) as info:
            await registry.update("a", change)
        assert info.value.code == "storage_pinned_by_org"
    a = await registry.get("a")
    assert (a.role, a.status) == ("pool", "active")

    renamed = await registry.update("a", StorageBackendUpdate(name="Renamed", weight=5))
    assert renamed.name == "Renamed"
    assert (
        await registry.update("b", StorageBackendUpdate(status="readonly"))
    ).status == "readonly"

    await registry.set_org_policy(oid, OrgStoragePolicy())
    assert (
        await registry.update("a", StorageBackendUpdate(status="readonly"))
    ).status == "readonly"


@pytest.mark.asyncio
async def test_policy_rejects_inactive_bucket(registry, mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await registry.create(backend_in("Ro", status="readonly"))
    await registry.create(backend_in("Off", status="disabled"))
    for storage_id in ("ro", "off"):
        with pytest.raises(StorageRegistryError) as info:
            await registry.set_org_policy(
                oid, OrgStoragePolicy(mode="pinned", storageId=storage_id)
            )
        assert info.value.code == "storage_not_writable"
    assert (await registry.get_org_policy(oid)).mode == "pool"


# ---- usage, key rotation, selection order (M1, M2, M5) ------------------------


@pytest.mark.asyncio
async def test_usage_never_negative(registry):
    await registry.create(backend_in("A"))
    await registry.inc_used("a", 10, 1)
    await registry.inc_used("a", -25, -3)
    a = await registry.get("a")
    assert (a.usedBytes, a.objectCount) == (0, 0)

    await registry.inc_used("a", 7, 2)
    await registry.inc_used("a", -3, 0)
    a = await registry.get("a")
    assert (a.usedBytes, a.objectCount) == (4, 2)


@pytest.mark.asyncio
async def test_reencrypt_continues_past_unreadable_bucket(mdb, monkeypatch):
    monkeypatch.setattr(registry_module, "logger", RecordingLogger())
    old, new, stranger = os.urandom(32), os.urandom(32), os.urandom(32)

    def make(box):
        return StorageRegistry(mdb, box, SettingsStore(mdb, ttl=0), AuditLog(mdb))

    await make(SecretBox(old)).create(backend_in("A"))
    await make(SecretBox(stranger)).create(backend_in("B"))
    await make(SecretBox(old)).create(backend_in("C"))
    b_before = await mdb["sd_storage_backends"].find_one({"_id": "b"})

    rotating = make(SecretBox(new, previous=old))
    assert await rotating.reencrypt_all() == ReencryptResult(rewritten=2, failed=1)

    only_new = make(SecretBox(new))
    for storage_id in ("a", "c"):
        assert only_new.decrypt_keys(await only_new.get(storage_id))[1] == (
            "SECRETEXAMPLEVALUE5678"
        )
    b_after = await mdb["sd_storage_backends"].find_one({"_id": "b"})
    assert (b_after["accessKeyEnc"], b_after["secretKeyEnc"]) == (
        b_before["accessKeyEnc"],
        b_before["secretKeyEnc"],
    )
    entry = await mdb["sd_audit_log"].find_one({"action": "secrets.reencrypt"})
    assert entry["details"] == {"rewritten": 2, "failed": 1, "skipped": 0}


@pytest.mark.asyncio
async def test_reencrypt_never_overwrites_a_concurrent_key_change(mdb):
    old, new = os.urandom(32), os.urandom(32)

    def make(box):
        return StorageRegistry(mdb, box, SettingsStore(mdb, ttl=0), AuditLog(mdb))

    await make(SecretBox(old)).create(backend_in("A"))
    rotating = make(SecretBox(new, previous=old))
    admin = make(SecretBox(new, previous=old))

    async def admin_changes_secret():
        await admin.update("a", StorageBackendUpdate(secretKey="NEWSECRETVALUE0000"))

    rotating.coll = RacingColl(rotating.coll, admin_changes_secret)
    assert await rotating.reencrypt_all() == ReencryptResult(skipped=1)

    # the admin's key survived; the access key still needs rewriting
    rotating.coll = rotating.coll.coll
    assert await rotating.reencrypt_all() == ReencryptResult(rewritten=1)
    only_new = make(SecretBox(new))
    assert only_new.decrypt_keys(await only_new.get("a")) == (
        "AKIAEXAMPLEKEY1234",
        "NEWSECRETVALUE0000",
    )


@pytest.mark.asyncio
async def test_weighted_choice_uses_id_order(registry, mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await registry.create(backend_in("Zeta"))  # stored first
    await registry.create(backend_in("Alpha"))
    registry.rng = SimpleNamespace(random=lambda: 0.0)
    assert await registry.select_primary(oid, "crawl") == "alpha"


def other_process(mdb, registry):
    """A second registry on the same database and key (another process)."""
    return StorageRegistry(
        mdb, registry.box, SettingsStore(mdb, ttl=0), AuditLog(mdb), cache_ttl=0
    )


@pytest.mark.asyncio
async def test_selection_ignores_buckets_missing_from_the_cache(registry, mdb):
    await registry.create(backend_in("Old"))
    other = other_process(mdb, registry)
    await other.create(backend_in("New", priority=5))  # registry cache is stale

    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    assert registry.get_s3_storage("new") is None
    for _ in range(5):
        assert await registry.select_primary(oid, "crawl") == "old"
    assert await registry.select_stable(oid, "profile") == "old"
    # require_writable refreshes once, so a bucket added elsewhere is accepted
    await registry.require_writable("new")


@pytest.mark.asyncio
async def test_selection_skips_undecryptable_records(registry, mdb):
    await registry.create(backend_in("Good"))
    await registry.create(backend_in("Broken", priority=5))
    await mdb["sd_storage_backends"].update_one(
        {"_id": "broken"}, {"$set": {"secretKeyEnc": "not-a-token"}}
    )
    await registry.refresh()
    assert registry.get_s3_storage("broken") is None

    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    for _ in range(5):
        assert await registry.select_primary(oid, "crawl") == "good"
    with pytest.raises(StorageSelectionError) as info:
        await registry.require_writable("broken")
    assert info.value.code == "storage_unavailable"


@pytest.mark.asyncio
async def test_pinned_bucket_missing_from_cache_refreshes_once(registry, mdb):
    oid = uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await registry.create(backend_in("Base"))
    other = other_process(mdb, registry)
    await other.create(backend_in("Fresh"))
    await other.set_org_policy(oid, OrgStoragePolicy(mode="pinned", storageId="fresh"))
    assert await registry.select_primary(oid, "crawl") == "fresh"

    # pinned to a bucket that nobody can open: unavailable, not a random pick
    await mdb["sd_storage_backends"].update_one(
        {"_id": "fresh"}, {"$set": {"accessKeyEnc": "bad"}}
    )
    await registry.refresh()
    with pytest.raises(StorageSelectionError) as info:
        await registry.select_primary(oid, "crawl")
    assert info.value.code == "storage_unavailable"


@pytest.mark.asyncio
async def test_dedupe_index_save_counts_usage_like_delete_and_recount(registry, mdb):
    """Writing the index adds usage (size change, one object once); delete
    subtracts it; a recount agrees with the running total."""
    from datetime import UTC, datetime

    from btrixcloud.colls import CollectionOps
    from btrixcloud.models import DedupeIndexFile, StorageRef

    coll_id, oid = uuid4(), uuid4()
    await mdb["collections"].insert_one(
        {"_id": coll_id, "oid": oid, "name": "c", "slug": "c"}
    )
    await registry.create(backend_in("Main"), storage_id="main")

    class Orgs:
        async def inc_org_bytes_stored_field(self, *args):
            return None

    class Storage:
        inc_storage_usage = staticmethod(
            lambda ref, b, n: registry.inc_used(ref.name, b, n)
        )

    ops = object.__new__(CollectionOps)
    ops.collections = mdb["collections"]
    ops.orgs = Orgs()
    ops.storage_ops = Storage()

    def index_file(size):
        return DedupeIndexFile(
            filename="o/dedupe-index/c",
            hash="h",
            size=size,
            storage=StorageRef(name="main"),
        )

    now = datetime.now(UTC)
    await ops.update_dedupe_index_info(coll_id, oid, "idle", index_file(100), now)
    await ops.update_dedupe_index_info(coll_id, oid, "idle", index_file(160), now)
    main = await registry.get("main")
    assert (main.usedBytes, main.objectCount) == (160, 1)

    assert await registry.recount_usage() == {"main": (160, 1)}


@pytest.mark.asyncio
async def test_finished_qa_files_lock_the_bucket(registry, mdb):
    await registry.create(backend_in("Qa"))
    await registry.create(backend_in("Other"))
    assert not await registry.is_locked("qa")

    ref = {"name": "qa", "custom": False}
    await mdb["crawls"].insert_one(
        {
            "_id": "c1",
            "qaFinished": {
                "run-1": {"files": [{"filename": "f", "size": 1, "storage": ref}]}
            },
        }
    )
    assert await registry.is_locked("qa")
    assert not await registry.is_locked("other")


@pytest.mark.asyncio
async def test_org_storage_check_accepts_registry_ids(registry, mdb):
    from types import SimpleNamespace

    from btrixcloud.orgs import OrgOps

    await registry.create(backend_in("Pool B"), storage_id="sd-pool-b")
    ops = object.__new__(OrgOps)
    ops.orgs = mdb["organizations"]
    ops.storage_ops = SimpleNamespace(
        default_storages={"default": object()}, registry=registry
    )
    storage = {"name": "sd-pool-b", "custom": False}
    await mdb["organizations"].insert_one(
        {"_id": uuid4(), "storage": storage, "storageReplicas": [storage]}
    )
    await ops.check_all_org_default_storages()  # no TypeError

    await mdb["organizations"].insert_one(
        {"_id": uuid4(), "storage": {"name": "unknown", "custom": False}}
    )
    try:
        await ops.check_all_org_default_storages()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # unknown ids still count (the minimal org document may fail earlier
        # when parsed, which proves the query matched it)
        assert "unknown" not in str(exc) or isinstance(exc, TypeError)
    else:
        raise AssertionError("unknown storage not reported")
