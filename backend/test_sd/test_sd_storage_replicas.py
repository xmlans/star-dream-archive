import asyncio
from datetime import timedelta

import pytest
import requests

from btrixcloud.models import CrawlFile, StorageRef
from btrixcloud.sd.file_catalog import FileEntry, FileRef
from btrixcloud.sd.storage_admin import StorageAdmin
from btrixcloud.sd.storage_replicas import (
    REPLICAS_COLLECTION,
    FileReplica,
    ReplicaState,
    ReplicaStore,
    replica_id,
)
from btrixcloud.utils import dt_now
from test_sd.conftest import put_bytes, register_bucket


def entry(name, storage="default", size=5, oid=None):
    return FileEntry(FileRef("crawls", "c1", "files"), oid, name, size, "h", storage)


@pytest.mark.asyncio
async def test_record_and_query(mdb):
    store = ReplicaStore(mdb)
    await store.record(entry("o/a.wacz"), "r1", state=ReplicaState.PENDING)
    await store.record(
        entry("o/a.wacz"), "r1", state=ReplicaState.VERIFIED, sha256="ab"
    )
    await store.record(entry("o/a.wacz"), "r2", state=ReplicaState.COPIED)
    await store.record(entry("o/b.wacz", size=7), "r1", state=ReplicaState.VERIFIED)

    assert await mdb[REPLICAS_COLLECTION].count_documents({}) == 3
    doc = await mdb[REPLICAS_COLLECTION].find_one({"_id": replica_id("r1", "o/a.wacz")})
    replica = FileReplica.from_doc(doc)
    assert (replica.state, replica.sha256, replica.sourceStorageId) == (
        ReplicaState.VERIFIED,
        "ab",
        "default",
    )
    assert replica.verifiedAt is not None and replica.copiedAt is not None
    assert FileRef.from_doc(replica.ref) == FileRef("crawls", "c1", "files")

    assert {r.storageId for r in await store.for_filename("o/a.wacz")} == {"r1", "r2"}
    assert await store.verified_for(["o/a.wacz", "o/b.wacz", "o/c.wacz"]) == {
        "o/a.wacz": ["r1"],
        "o/b.wacz": ["r1"],
    }
    assert await store.verified_for(["o/a.wacz"], exclude="r1") == {}
    assert await store.count("r1") == 2


@pytest.mark.asyncio
async def test_orphans_and_moves(mdb):
    store = ReplicaStore(mdb)
    await store.record(entry("o/a.wacz"), "r1", state=ReplicaState.VERIFIED)
    await store.record(entry("o/b.wacz"), "r1", state=ReplicaState.VERIFIED)
    rid = replica_id("r1", "o/a.wacz")
    now = dt_now()

    assert [r.id for r in await store.live_batch(None, 10)] == [
        rid,
        replica_id("r1", "o/b.wacz"),
    ]
    await store.mark_orphan(rid, now + timedelta(days=1))
    assert [r.id for r in await store.live_batch(None, 10)] == [
        replica_id("r1", "o/b.wacz")
    ]
    assert await store.verified_for(["o/a.wacz"]) == {}  # never signed from
    assert await store.due_for_delete(now, 10) == []
    assert [r.id for r in await store.due_for_delete(now + timedelta(days=2), 10)] == [
        rid
    ]
    await store.clear_orphan(rid)
    assert len(await store.live_batch(None, 10)) == 2
    await store.remove(rid)
    assert await store.count("r1") == 1

    assert await store.move_source("o/b.wacz", "default", "new") == 1
    assert (await store.for_filename("o/b.wacz"))[0].sourceStorageId == "new"


@pytest.mark.asyncio
async def test_recount_bytes(sd_ops):
    store = sd_ops.replicas
    await store.record(
        entry("o/a.wacz", size=100), "default", state=ReplicaState.VERIFIED
    )
    await store.record(entry("o/b.wacz", size=50), "default", state=ReplicaState.COPIED)
    await store.record(entry("o/c.wacz", size=9), "default", state=ReplicaState.FAILED)
    assert await store.recount_bytes(sd_ops.registry.coll) == {"default": 150}
    assert (await sd_ops.registry.get("default")).replicaBytes == 150

    await sd_ops.registry.coll.update_one(
        {"_id": "default"}, {"$set": {"replicaBytes": 1}}
    )
    admin = StorageAdmin(sd_ops.registry, sd_ops.sd_settings)
    out = await admin.recalculate("default")
    assert out.replicaBytes == 150


async def fetch(url):
    resp = await asyncio.to_thread(
        requests.get,
        url,
        timeout=10,
        headers={"User-Agent": "Star Dream AI support@xmyun.org"},
    )
    return resp.status_code, resp.content


async def two_buckets(sd_ops, s3_bucket, s3_bucket_factory):
    replica_bucket = await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "rep", replica_bucket, role="replica")
    await put_bytes(s3_bucket, "o/a.wacz", b"primary")
    await put_bytes(replica_bucket, "o/a.wacz", b"replica")
    await put_bytes(s3_bucket, "o/b.wacz", b"primary-b")
    return replica_bucket


async def set_backend(ops, storage_id, **fields):
    await ops.registry.coll.update_one({"_id": storage_id}, {"$set": fields})
    await ops.registry.refresh()


@pytest.mark.asyncio
async def test_single_file_signed_from_replica_when_primary_failed(
    sd_ops, sd_org, s3_bucket, s3_bucket_factory
):
    await two_buckets(sd_ops, s3_bucket, s3_bucket_factory)
    await sd_ops.replicas.record(entry("o/a.wacz"), "rep", state=ReplicaState.VERIFIED)
    crawl_file = CrawlFile(
        filename="o/a.wacz", hash="h", size=7, storage=StorageRef(name="default")
    )
    presigned = sd_ops.presigned_urls

    url, _ = await sd_ops.get_presigned_url(sd_org, crawl_file)
    assert await fetch(url) == (200, b"primary")
    assert (await presigned.find_one({"_id": "o/a.wacz"}))["storage"] == "default"

    await set_backend(sd_ops, "default", health="failed")
    # A different process could still have cached a URL during the registry refresh.
    url, _ = await sd_ops.get_presigned_url(sd_org, crawl_file)
    assert await fetch(url) == (200, b"replica")
    assert (await presigned.find_one({"_id": "o/a.wacz"}))["storage"] == "rep"

    # a failed replica is not used either: back to the primary
    await set_backend(sd_ops, "rep", health="failed")
    url, _ = await sd_ops.get_presigned_url(sd_org, crawl_file)
    assert await fetch(url) == (200, b"primary")


@pytest.mark.asyncio
async def test_bulk_signing_keeps_order_and_falls_back_per_file(
    sd_ops, sd_org, s3_bucket, s3_bucket_factory
):
    await two_buckets(sd_ops, s3_bucket, s3_bucket_factory)
    await sd_ops.replicas.record(entry("o/a.wacz"), "rep", state=ReplicaState.VERIFIED)
    await set_backend(sd_ops, "default", status="disabled")

    urls, expire_at = await sd_ops.get_presigned_urls_for_ref(
        sd_org, StorageRef(name="default"), ["o/a.wacz", "o/b.wacz"]
    )
    assert expire_at > dt_now()
    # a.wacz has a verified replica, b.wacz has none and stays on its bucket
    assert [await fetch(u) for u in urls] == [(200, b"replica"), (200, b"primary-b")]
    stored = {d["_id"]: d["storage"] async for d in sd_ops.presigned_urls.find({})}
    assert stored == {"o/a.wacz": "rep", "o/b.wacz": "default"}


@pytest.mark.asyncio
async def test_copied_replica_is_not_used(sd_ops, sd_org, s3_bucket, s3_bucket_factory):
    await two_buckets(sd_ops, s3_bucket, s3_bucket_factory)
    await sd_ops.replicas.record(entry("o/a.wacz"), "rep", state=ReplicaState.COPIED)
    await set_backend(sd_ops, "default", health="failed")
    refs = await sd_ops.sign_storage_refs(StorageRef(name="default"), ["o/a.wacz"])
    assert refs == {"o/a.wacz": StorageRef(name="default")}
