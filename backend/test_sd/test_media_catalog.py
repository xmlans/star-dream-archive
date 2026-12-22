"""Book and audio files share the existing storage worker and bucket locks."""

import hashlib
from uuid import uuid4

import pytest

from btrixcloud.sd.file_catalog import (
    CATALOG_COLLECTIONS,
    MEDIA_FILES,
    CatalogCursor,
    FileRef,
    count_files,
    entries_of,
    find_entry,
    iter_docs,
    repoint,
)
from btrixcloud.sd.storage_migrate import Migrator, UnitOutcome
from btrixcloud.sd.storage_org_cleanup import (
    ORG_CLEANUP_DELAY,
    RETRY_AFTER,
    OrgPrefixCleanup,
)
from btrixcloud.sd.storage_registry import StorageRegistryError
from btrixcloud.sd.storage_replicas import ReplicaState
from btrixcloud.sd.storage_replication import Replicator
from btrixcloud.sd.storage_verify import deep_check
from btrixcloud.utils import dt_now
from test_sd.conftest import get_bytes, put_bytes, register_bucket


def media(oid, data, kind="ebook"):
    ident = uuid4()
    return {
        "_id": ident,
        "oid": oid,
        "kind": kind,
        "filename": f"{oid}/media/{ident.hex}",
        "size": len(data),
        "hash": hashlib.sha256(data).hexdigest(),
        "storage": {"name": "default", "custom": False},
        "publication": {"title": "Local test"},
    }


@pytest.mark.parametrize("kind", ["ebook", "audiobook"])
def test_media_root_entry_offline(kind):
    assert CATALOG_COLLECTIONS[:4] == (
        "crawls",
        "profiles",
        "file_uploads",
        "collections",
    )
    doc = media(uuid4(), b"test", kind)
    [entry] = entries_of(MEDIA_FILES, doc)
    assert entry.ref == FileRef(MEDIA_FILES, doc["_id"], "")
    assert entry.oid == doc["oid"] and entry.hash == doc["hash"]
    assert not entries_of(MEDIA_FILES, doc, "other")
    assert not entries_of(MEDIA_FILES, dict(doc, retiring=True))
    doc["storage"]["custom"] = True
    assert not entries_of(MEDIA_FILES, doc)


@pytest.mark.asyncio
async def test_media_replication_migration_and_accounting(
    mdb, sd_ops, s3_bucket, s3_bucket_factory
):
    registry = sd_ops.registry
    replica, target = await s3_bucket_factory(), await s3_bucket_factory()
    await register_bucket(registry, "backup", replica, role="replica")
    await register_bucket(registry, "next", target)
    oid = uuid4()
    data = b"local audiobook sample"
    doc = media(oid, data, "audiobook")
    key = doc["filename"]
    await put_bytes(s3_bucket, key, data)
    await mdb[MEDIA_FILES].insert_one(doc)
    # A file protects the backend even before the first usage increment.
    assert await registry.is_locked("default")
    assert await registry.recount_usage() == {"default": (len(data), 1)}
    assert await count_files(mdb, oid=uuid4()) == (0, 0)
    cursor = CatalogCursor(3, uuid4())
    [(after, [entry])] = [row async for row in iter_docs(mdb, oid=oid, after=cursor)]
    assert not [row async for row in iter_docs(mdb, after=after)]

    await sd_ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    worker = Replicator(mdb, registry, sd_ops.sd_settings, rescan_seconds=0)
    assert (await worker.run_slice()).copied == 1
    assert await get_bytes(replica, key) == data
    [copy] = await worker.replicas.for_filename(key)
    assert copy.state == ReplicaState.VERIFIED and copy.ref == entry.ref.to_doc()
    assert (await registry.get("backup")).replicaBytes == len(data)

    result = await Migrator(mdb, registry).migrate(
        entry, "default", "next", delete_after_days=0
    )
    assert result.outcome == UnitOutcome.DONE
    assert await get_bytes(target, key) == data
    assert await registry.compute_usage() == {"next": (len(data), 1)}
    assert (await registry.get("default")).usedBytes == 0
    assert (await registry.get("next")).usedBytes == len(data)
    with pytest.raises(StorageRegistryError, match="storage_in_use"):
        await registry.ensure_deletable("next")
    assert (await worker.replicas.for_filename(key))[0].sourceStorageId == "next"
    assert (await mdb[MEDIA_FILES].find_one({"_id": doc["_id"]}))["publication"] == doc[
        "publication"
    ]
    error, _ = await deep_check(
        registry.get_s3_storage("next"), key, len(data), doc["hash"]
    )
    assert error is None
    assert await registry.is_locked("default")  # delayed source delete
    assert (await sd_ops.pending_deletes.process_due(registry)).deleted == 1
    assert not await registry.is_locked("default")
    assert await get_bytes(s3_bucket, key) is None


@pytest.mark.asyncio
async def test_deleted_org_does_not_leave_media_in_active_catalog(
    mdb, sd_ops, s3_bucket
):
    oid, keep = uuid4(), uuid4()
    registry = sd_ops.registry
    doomed = media(oid, b"old")
    other = media(keep, b"keep")
    [entry] = entries_of(MEDIA_FILES, doomed)
    await mdb.organizations.insert_one({"_id": oid})
    await mdb[MEDIA_FILES].insert_many([doomed, other])
    await registry.recount_usage()
    await put_bytes(s3_bucket, doomed["filename"], b"old")
    await put_bytes(s3_bucket, other["filename"], b"keep")
    now = dt_now()
    cleanup = OrgPrefixCleanup(mdb, clock=lambda: now)
    await cleanup.schedule(oid)
    now += ORG_CLEANUP_DELAY
    assert await cleanup.run_due(registry) == 0
    assert await find_entry(mdb, entry.ref, entry.filename) == entry

    await mdb.organizations.delete_one({"_id": oid})
    await registry.coll.update_one({"_id": "default"}, {"$set": {"health": "failed"}})
    await registry.refresh()
    now += RETRY_AFTER
    assert await cleanup.run_due(registry) == 0
    assert await find_entry(mdb, entry.ref, entry.filename) is None
    assert not await repoint(mdb, entry, "default", "other")
    assert await count_files(mdb, oid=oid) == (0, 0)
    assert await registry.compute_usage() == {"default": (7, 2)}

    await registry.coll.update_one({"_id": "default"}, {"$set": {"health": "ok"}})
    await registry.refresh()
    now += RETRY_AFTER
    assert await cleanup.run_due(registry) == 1
    assert await cleanup.run_due(registry) == 0
    assert await get_bytes(s3_bucket, doomed["filename"]) is None
    assert await get_bytes(s3_bucket, other["filename"]) == b"keep"
    assert not await mdb[MEDIA_FILES].find_one({"oid": oid})
    assert await registry.compute_usage() == {"default": (4, 1)}
    assert (await registry.get("default")).usedBytes == 4
