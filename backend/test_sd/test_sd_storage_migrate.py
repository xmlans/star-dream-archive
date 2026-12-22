import hashlib
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio

from btrixcloud.sd.file_catalog import FileEntry, FileRef, find_entry
from btrixcloud.sd.storage_cleanup import PENDING_COLLECTION
from btrixcloud.sd.storage_migrate import Migrator, UnitOutcome
from btrixcloud.sd.storage_replicas import ReplicaState, ReplicaStore
from btrixcloud.sd.storage_verify import CHECKS_COLLECTION, FileCheckKind, FileChecks
from btrixcloud.utils import dt_now
from test_sd.conftest import get_bytes, put_bytes, register_bucket

DATA = b"warc-bytes" * 300
REF = FileRef("crawls", "c1", "files")


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.asyncio
async def test_existing_target_is_not_clobbered_offline(monkeypatch):
    from btrixcloud.sd import storage_migrate

    migrator = Migrator(MagicMock(), MagicMock())
    entry = FileEntry(REF, None, "file", len(DATA), sha(DATA), "a")
    monkeypatch.setattr(storage_migrate, "find_entry", AsyncMock(return_value=entry))
    monkeypatch.setattr(storage_migrate, "head_size", AsyncMock(return_value=4))
    copy = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr(storage_migrate, "copy_object", copy)
    monkeypatch.setattr(storage_migrate, "delete_object", delete)
    result = await migrator.migrate(entry, "a", "b", delete_after_days=1)
    assert result.outcome == UnitOutcome.FAILED
    copy.assert_not_awaited()
    delete.assert_not_awaited()


@pytest_asyncio.fixture
async def world(sd_ops, s3_bucket, s3_bucket_factory):
    mdb = sd_ops.registry.mdb
    target = await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "new", target)
    await put_bytes(s3_bucket, "o/c1/a.wacz", DATA)
    await mdb["crawls"].insert_one(
        {
            "_id": "c1",
            "files": [
                {
                    "filename": "o/c1/a.wacz",
                    "size": len(DATA),
                    "hash": sha(DATA),
                    "storage": {"name": "default", "custom": False},
                }
            ],
        }
    )
    await sd_ops.registry.inc_used("default", len(DATA), 1)
    return sd_ops, target


async def current(mdb):
    return await find_entry(mdb, REF, "o/c1/a.wacz")


@pytest.mark.asyncio
async def test_migrates_one_file(world, s3_bucket):
    ops, target = world
    mdb = ops.registry.mdb
    op_id = uuid4()
    await mdb["presigned_urls"].insert_one({"_id": "o/c1/a.wacz", "storage": "default"})
    entry = await current(mdb)
    await ReplicaStore(mdb).record(entry, "rep", state=ReplicaState.VERIFIED)
    await FileChecks(mdb).record(
        "default", entry.filename, FileCheckKind.QUICK, ok=False, error="timeout"
    )

    result = await Migrator(mdb, ops.registry).migrate(
        entry, "default", "new", delete_after_days=3, op_id=op_id
    )

    assert (result.outcome, result.bytes) == (UnitOutcome.DONE, len(DATA))
    assert await get_bytes(target, "o/c1/a.wacz") == DATA
    assert await get_bytes(s3_bucket, "o/c1/a.wacz") == DATA  # deleted later
    assert (await current(mdb)).storage_name == "new"
    assert await mdb["presigned_urls"].count_documents({}) == 0
    assert (await ops.registry.get("default")).usedBytes == 0
    assert (await ops.registry.get("new")).usedBytes == len(DATA)
    replica = (await ReplicaStore(mdb).for_filename("o/c1/a.wacz"))[0]
    assert replica.sourceStorageId == "new"
    assert await mdb[CHECKS_COLLECTION].count_documents({}) == 0
    pending = await mdb[PENDING_COLLECTION].find_one({})
    assert (pending["storageId"], pending["opId"], pending["reason"]) == (
        "default",
        op_id,
        "migrated",
    )
    delay = pending["notBefore"] - dt_now()
    assert timedelta(days=2, hours=23) < delay <= timedelta(days=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [DATA, DATA[:-1] + b"X"], ids=["resume", "conflict"])
async def test_existing_target_verified_before_reuse(world, prior):
    ops, target = world
    mdb = ops.registry.mdb
    await put_bytes(target, "o/c1/a.wacz", prior)
    result = await Migrator(mdb, ops.registry).migrate(
        await current(mdb), "default", "new", delete_after_days=1
    )
    assert await get_bytes(target, "o/c1/a.wacz") == prior
    if prior == DATA:
        assert result.outcome == UnitOutcome.DONE
        assert (await current(mdb)).storage_name == "new"
    else:
        assert result.outcome == UnitOutcome.FAILED
        assert result.error == "target_sha256_mismatch"
        assert (await current(mdb)).storage_name == "default"


@pytest.mark.asyncio
async def test_corrupt_source_is_not_switched(world, s3_bucket):
    ops, target = world
    mdb = ops.registry.mdb
    await put_bytes(s3_bucket, "o/c1/a.wacz", DATA[:-1] + b"X")  # same size, bit rot
    entry = await current(mdb)

    result = await Migrator(mdb, ops.registry).migrate(
        entry, "default", "new", delete_after_days=3
    )

    assert (result.outcome, result.error) == (UnitOutcome.FAILED, "sha256_mismatch")
    assert await get_bytes(target, "o/c1/a.wacz") is None
    assert (await current(mdb)).storage_name == "default"
    check = await mdb[CHECKS_COLLECTION].find_one({})
    assert (check["storageId"], check["kind"], check["error"]) == (
        "default",
        "deep",
        "sha256_mismatch",
    )
    assert await mdb[PENDING_COLLECTION].count_documents({}) == 0


@pytest.mark.asyncio
async def test_record_without_sha256_is_read_back(world):
    ops, target = world
    mdb = ops.registry.mdb
    await mdb["crawls"].update_one({"_id": "c1"}, {"$set": {"files.0.hash": "md5:abc"}})
    result = await Migrator(mdb, ops.registry).migrate(
        await current(mdb), "default", "new", delete_after_days=0
    )
    assert result.outcome == UnitOutcome.DONE
    assert await get_bytes(target, "o/c1/a.wacz") == DATA


@pytest.mark.asyncio
async def test_missing_source_object(world):
    ops, _ = world
    mdb = ops.registry.mdb
    entry = await current(mdb)
    await mdb["crawls"].update_one(
        {"_id": "c1"}, {"$set": {"files.0.filename": "o/c1/gone.wacz"}}
    )
    gone = FileEntry(REF, None, "o/c1/gone.wacz", entry.size, entry.hash, "default")
    result = await Migrator(mdb, ops.registry).migrate(
        gone, "default", "new", delete_after_days=0
    )
    assert (result.outcome, result.error) == (UnitOutcome.FAILED, "object_missing")


@pytest.mark.asyncio
async def test_changed_records_are_skipped(world):
    ops, target = world
    mdb = ops.registry.mdb
    entry = await current(mdb)

    class RacingMigrator(Migrator):
        async def _verify_copy(self, entry, dst, digest):
            # the crawl is deleted while its file is being copied
            await mdb["crawls"].delete_one({"_id": "c1"})
            return await super()._verify_copy(entry, dst, digest)

    result = await RacingMigrator(mdb, ops.registry).migrate(
        entry, "default", "new", delete_after_days=0
    )
    assert result.outcome == UnitOutcome.SKIPPED
    assert await get_bytes(target, "o/c1/a.wacz") is None  # copy removed again

    # already gone before the copy: nothing is copied
    result = await Migrator(mdb, ops.registry).migrate(
        entry, "default", "new", delete_after_days=0
    )
    assert result.outcome == UnitOutcome.SKIPPED
