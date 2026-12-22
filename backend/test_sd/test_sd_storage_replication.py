import hashlib
from datetime import timedelta

import pytest
import pytest_asyncio

from btrixcloud.sd.file_catalog import FileEntry, FileRef
from btrixcloud.sd.storage_models import StorageBackend
from btrixcloud.sd.storage_replicas import (
    REPLICAS_COLLECTION,
    FileReplica,
    ReplicaState,
    replica_id,
)
from btrixcloud.sd.storage_replication import (
    STATE_KEY,
    Replicator,
    missing_targets,
)
from btrixcloud.sd.storage_verify import CHECKS_COLLECTION
from btrixcloud.sd.worker_jobs import load_state
from btrixcloud.utils import dt_now
from test_sd.conftest import get_bytes, put_bytes, register_bucket

A, B, P = b"content-a" * 100, b"content-b" * 50, b"profile" * 10


def sha(data):
    return hashlib.sha256(data).hexdigest()


def rec(name, data, storage="default", digest=None):
    return {
        "filename": name,
        "size": len(data),
        "hash": digest or sha(data),
        "storage": {"name": storage, "custom": False},
    }


class Clock:
    def __init__(self):
        self.now = dt_now()

    def __call__(self):
        return self.now


@pytest_asyncio.fixture
async def world(sd_ops, s3_bucket, s3_bucket_factory):
    mdb = sd_ops.registry.mdb
    rep1, rep2 = await s3_bucket_factory(), await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "rep1", rep1, role="replica", priority=10)
    await register_bucket(sd_ops.registry, "rep2", rep2, role="replica")
    await put_bytes(s3_bucket, "o/c1/a.wacz", A)
    await put_bytes(s3_bucket, "o/c1/b.wacz", B)
    await put_bytes(s3_bucket, "o/profiles/p.tar.gz", P)
    await mdb["crawls"].insert_one(
        {"_id": "c1", "files": [rec("o/c1/a.wacz", A), rec("o/c1/b.wacz", B)]}
    )
    await mdb["profiles"].insert_one(
        {"_id": "p1", "resource": rec("o/profiles/p.tar.gz", P)}
    )
    clock = Clock()
    replicator = Replicator(
        mdb,
        sd_ops.registry,
        sd_ops.sd_settings,
        clock=clock,
        rescan_seconds=0,
        deletion_delay_days=1,
    )
    return sd_ops, replicator, clock, rep1, rep2


async def states(mdb):
    return {d["_id"]: d["state"] async for d in mdb[REPLICAS_COLLECTION].find({})}


def backend(storage_id, priority=0):
    return StorageBackend(
        id=storage_id,
        name=storage_id,
        endpointUrl="https://s3.test/",
        bucket="b-" + storage_id,
        accessKeyEnc="x",
        secretKeyEnc="x",
        role="replica",
        priority=priority,
    )


def replica(storage_id, state, error=None, delete_after=None):
    return FileReplica(
        id=replica_id(storage_id, "f"),
        storageId=storage_id,
        sourceStorageId="p",
        filename="f",
        state=state,
        error=error,
        deleteAfter=delete_after,
    )


def test_missing_targets():
    entry = FileEntry(FileRef("crawls", "c", "files"), None, "f", 1, "h", "p")
    targets = [backend("r1", 10), backend("r2"), backend("r3")]
    ids = lambda found: [b.id for b in found]  # noqa: E731

    assert ids(missing_targets(entry, [], targets, 0)) == []
    assert ids(missing_targets(entry, [], targets, 1)) == ["r1"]
    assert ids(missing_targets(entry, [], targets, 2)) == ["r1", "r2"]
    assert ids(missing_targets(entry, [], targets, "all")) == ["r1", "r2", "r3"]
    have_r9 = [replica("r9", ReplicaState.VERIFIED)]  # in a bucket no longer eligible
    assert ids(missing_targets(entry, have_r9, targets, 1)) == []
    assert ids(missing_targets(entry, have_r9, targets, "all")) == ["r1", "r2", "r3"]
    # pending, retryable failures and orphans do not count
    others = [
        replica("r1", ReplicaState.PENDING),
        replica("r2", ReplicaState.FAILED, "timeout"),
        replica("r3", ReplicaState.VERIFIED, delete_after=dt_now()),
    ]
    assert ids(missing_targets(entry, others, targets, "all")) == ["r1", "r2", "r3"]
    # a corrupt source is not copied again
    bad = [replica("r1", ReplicaState.FAILED, "source_sha256_mismatch")]
    assert ids(missing_targets(entry, bad, targets, 1)) == []


@pytest.mark.asyncio
async def test_copies_to_the_highest_priority_replica(world):
    ops, replicator, _, rep1, rep2 = world
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})

    stats = await replicator.run_slice()

    assert (stats.copied, stats.passes_finished) == (3, 1)
    assert await states(ops.registry.mdb) == {
        "rep1/o/c1/a.wacz": "verified",
        "rep1/o/c1/b.wacz": "verified",
        "rep1/o/profiles/p.tar.gz": "verified",
    }
    assert await get_bytes(rep1, "o/c1/a.wacz") == A
    assert await get_bytes(rep2, "o/c1/a.wacz") is None
    assert (await ops.registry.get("rep1")).replicaBytes == len(A) + len(B) + len(P)
    state = await load_state(ops.registry.mdb, STATE_KEY)
    assert state["cursor"] is None and state["passFinishedAt"]

    again = await replicator.run_slice()
    assert again.copied == 0 and again.passes_finished == 1


@pytest.mark.asyncio
async def test_all_and_zero(world):
    ops, replicator, _, _, rep2 = world
    assert (await replicator.run_slice()).copied == 0  # replicaCount defaults to 0

    await ops.sd_settings.update_system({"storage": {"replicaCount": "all"}})
    assert (await replicator.run_slice()).copied == 6
    assert await get_bytes(rep2, "o/profiles/p.tar.gz") == P


@pytest.mark.asyncio
async def test_existing_copy_is_recorded_then_verified(world):
    ops, replicator, _, rep1, _ = world
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    await put_bytes(rep1, "o/c1/a.wacz", A)  # copied earlier by upstream rclone

    stats = await replicator.run_slice()

    assert (stats.found, stats.copied, stats.verified) == (1, 2, 1)
    doc = await ops.registry.mdb[REPLICAS_COLLECTION].find_one(
        {"_id": "rep1/o/c1/a.wacz"}
    )
    assert doc["state"] == "verified" and doc["sha256"] == sha(A)


@pytest.mark.asyncio
async def test_corrupt_same_size_replica_is_repaired_in_next_pass(world):
    ops, replicator, _, rep1, _ = world
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    await put_bytes(rep1, "o/c1/a.wacz", b"x" * len(A))
    await replicator.run_slice()
    assert (await states(ops.registry.mdb))["rep1/o/c1/a.wacz"] == "failed"
    await replicator.run_slice()
    assert await get_bytes(rep1, "o/c1/a.wacz") == A
    assert (await states(ops.registry.mdb))["rep1/o/c1/a.wacz"] == "verified"


@pytest.mark.asyncio
async def test_corrupt_source_is_reported_not_retried(world):
    ops, replicator, _, rep1, _ = world
    mdb = ops.registry.mdb
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    await mdb["crawls"].update_one(
        {"_id": "c1"},
        {"$set": {"files.1.hash": "0" * 64}},  # b.wacz record is wrong
    )

    stats = await replicator.run_slice()

    assert stats.failed == 1
    doc = await mdb[REPLICAS_COLLECTION].find_one({"_id": "rep1/o/c1/b.wacz"})
    assert (doc["state"], doc["error"]) == ("failed", "source_sha256_mismatch")
    assert await get_bytes(rep1, "o/c1/b.wacz") is None
    check = await mdb[CHECKS_COLLECTION].find_one({"filename": "o/c1/b.wacz"})
    assert (check["storageId"], check["kind"], check["ok"]) == (
        "default",
        "deep",
        False,
    )
    assert (await replicator.run_slice()).failed == 0  # not copied again


@pytest.mark.asyncio
async def test_orphans_are_deleted_after_the_delay(world):
    ops, replicator, clock, rep1, _ = world
    mdb = ops.registry.mdb
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    await replicator.run_slice()
    await mdb["crawls"].delete_one({"_id": "c1"})

    stats = await replicator.run_slice()
    assert stats.orphaned == 2
    assert await get_bytes(rep1, "o/c1/a.wacz") == A  # kept for the delay

    clock.now += timedelta(days=2)
    stats = await replicator.run_slice()
    assert stats.deleted == 2
    assert await get_bytes(rep1, "o/c1/a.wacz") is None
    assert set(await states(mdb)) == {"rep1/o/profiles/p.tar.gz"}


@pytest.mark.asyncio
async def test_finished_qa_file_is_not_an_orphan(world):
    ops, replicator, _, _, _ = world
    mdb = ops.registry.mdb
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    await mdb["crawls"].update_one(
        {"_id": "c1"}, {"$set": {"qa": {"files": [rec("o/c1/a.wacz", A)]}, "files": []}}
    )
    await replicator.run_slice()
    await mdb["crawls"].update_one(
        {"_id": "c1"},
        {
            "$set": {"qaFinished.run1": {"files": [rec("o/c1/a.wacz", A)]}},
            "$unset": {"qa": ""},
        },
    )

    stats = await replicator.run_slice()

    assert stats.orphaned == 0
    doc = await mdb[REPLICAS_COLLECTION].find_one({"_id": "rep1/o/c1/a.wacz"})
    assert doc["deleteAfter"] is None
    assert doc["ref"]["path"] == "qaFinished.run1.files"


@pytest.mark.asyncio
async def test_resumes_from_cursor(world):
    ops, replicator, _, _, _ = world
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})

    # already past its budget: one document, then stop
    first = await replicator.run_slice(budget_seconds=-1)
    assert (first.copied, first.passes_finished) == (2, 0)
    assert (await load_state(ops.registry.mdb, STATE_KEY))["cursor"]["lastId"] == "c1"

    second = await replicator.run_slice(budget_seconds=-1)
    assert (second.copied, second.passes_finished) == (1, 0)
    third = await replicator.run_slice()
    assert (third.copied, third.passes_finished) == (0, 1)


@pytest.mark.asyncio
async def test_failed_buckets_are_skipped(world):
    ops, replicator, _, _, rep2 = world
    registry = ops.registry
    await ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    await registry.coll.update_one({"_id": "rep1"}, {"$set": {"health": "failed"}})

    assert (await replicator.run_slice()).copied == 3
    assert await get_bytes(rep2, "o/c1/a.wacz") == A  # next replica bucket used

    await registry.coll.update_one({"_id": "default"}, {"$set": {"health": "failed"}})
    await registry.coll.update_one({"_id": "rep1"}, {"$set": {"health": "ok"}})
    await ops.sd_settings.update_system({"storage": {"replicaCount": 2}})
    stats = await replicator.run_slice()
    assert (stats.copied, stats.skipped) == (0, 3)  # source down: try later
