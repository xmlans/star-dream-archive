from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from btrixcloud.models import ProfileFile, StorageRef
from btrixcloud.sd.file_catalog import FileRef
from btrixcloud.sd.storage_cleanup import PENDING_COLLECTION, POSTPONE, PendingDeletes
from btrixcloud.utils import dt_now
from test_sd.conftest import get_bytes, put_bytes, register_bucket


class Clock:
    def __init__(self):
        self.now = dt_now()

    def __call__(self):
        return self.now


async def schedule(pending, name, ref=None, **extra):
    await pending.schedule(
        "default",
        name,
        ref=ref or FileRef("crawls", "c1", "files"),
        not_before=pending.clock() + timedelta(days=1),
        reason="migrated",
        **extra,
    )


@pytest.mark.asyncio
async def test_lost_claim_skips_s3_offline(monkeypatch):
    coll = MagicMock()
    coll.find.return_value.sort.return_value.limit.return_value.to_list = AsyncMock(
        return_value=[
            {
                "_id": "default/file",
                "storageId": "default",
                "filename": "file",
                "ref": FileRef("crawls", "c", "files").to_doc(),
                "revision": "old",
                "notBefore": dt_now(),
            }
        ]
    )
    coll.update_one = AsyncMock()
    coll.update_one.return_value.matched_count = 0
    delete = AsyncMock()
    monkeypatch.setattr("btrixcloud.sd.storage_cleanup.delete_object", delete)
    pending = PendingDeletes({PENDING_COLLECTION: coll, "crawls": AsyncMock()})
    result = await pending.process_due(MagicMock())
    assert result.deleted == 0
    delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_deletes_only_when_due(sd_ops, s3_bucket):
    clock = Clock()
    pending = PendingDeletes(sd_ops.registry.mdb, clock=clock)
    await put_bytes(s3_bucket, "o/a.wacz", b"x")
    await schedule(pending, "o/a.wacz", size=1)

    result = await pending.process_due(sd_ops.registry)
    assert result.deleted == 0 and await get_bytes(s3_bucket, "o/a.wacz") == b"x"

    clock.now += timedelta(days=1)
    result = await pending.process_due(sd_ops.registry)
    assert result.deleted == 1
    assert await get_bytes(s3_bucket, "o/a.wacz") is None
    assert await sd_ops.registry.mdb[PENDING_COLLECTION].count_documents({}) == 0


@pytest.mark.asyncio
async def test_rescheduling_during_reference_check_keeps_new_schedule(
    sd_ops, s3_bucket, monkeypatch
):
    from btrixcloud.sd import storage_cleanup

    mdb = sd_ops.registry.mdb
    clock = Clock()
    pending = PendingDeletes(mdb, clock=clock)
    await put_bytes(s3_bucket, "o/a.wacz", b"x")
    await schedule(pending, "o/a.wacz")
    clock.now += timedelta(days=1)

    async def reschedule(*args):
        await schedule(pending, "o/a.wacz")
        return None

    monkeypatch.setattr(storage_cleanup, "find_in_doc", reschedule)
    result = await pending.process_due(sd_ops.registry)
    assert result.deleted == 0
    assert await get_bytes(s3_bucket, "o/a.wacz") == b"x"
    doc = await mdb[PENDING_COLLECTION].find_one({})
    assert doc["notBefore"] == clock.now + timedelta(days=1)


@pytest.mark.asyncio
async def test_object_referenced_again_is_kept(sd_ops, s3_bucket):
    mdb = sd_ops.registry.mdb
    clock = Clock()
    pending = PendingDeletes(mdb, clock=clock)
    await put_bytes(s3_bucket, "o/a.wacz", b"x")
    await mdb["crawls"].insert_one(
        {
            "_id": "c1",
            "files": [
                {
                    "filename": "o/a.wacz",
                    "size": 1,
                    "hash": "h",
                    "storage": {"name": "default", "custom": False},
                }
            ],
        }
    )
    await schedule(pending, "o/a.wacz")
    clock.now += timedelta(days=2)
    result = await pending.process_due(sd_ops.registry)
    assert (result.dropped, result.deleted) == (1, 0)
    assert await get_bytes(s3_bucket, "o/a.wacz") == b"x"


@pytest.mark.asyncio
async def test_profile_in_use_postpones(sd_ops, s3_bucket):
    mdb = sd_ops.registry.mdb
    clock = Clock()
    pending = PendingDeletes(mdb, clock=clock)
    pid = uuid4()
    await put_bytes(s3_bucket, "o/profiles/p.tar.gz", b"x")
    await mdb["crawls"].insert_one({"_id": "c9", "profileid": pid, "state": "running"})
    await schedule(
        pending,
        "o/profiles/p.tar.gz",
        ref=FileRef("profiles", pid, "resource"),
        profile_id=pid,
    )
    clock.now += timedelta(days=2)

    result = await pending.process_due(sd_ops.registry)
    assert result.postponed == 1
    doc = await mdb[PENDING_COLLECTION].find_one({})
    assert doc["notBefore"] == clock.now + POSTPONE
    assert doc["lastError"] == "profile_in_use"

    await mdb["crawls"].update_one({"_id": "c9"}, {"$set": {"state": "complete"}})
    clock.now += POSTPONE
    assert (await pending.process_due(sd_ops.registry)).deleted == 1
    assert await get_bytes(s3_bucket, "o/profiles/p.tar.gz") is None


@pytest.mark.asyncio
async def test_failures_and_missing_buckets(sd_ops, s3_bucket_factory):
    mdb = sd_ops.registry.mdb
    clock = Clock()
    pending = PendingDeletes(mdb, clock=clock)
    other = await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "bad", other, secretKey="wrong-secret-key-1")
    await pending.schedule(
        "bad",
        "o/x.wacz",
        ref=FileRef("crawls", "c1", "files"),
        not_before=clock.now,
        reason="migrated",
    )
    await pending.schedule(
        "gone",
        "o/y.wacz",
        ref=FileRef("crawls", "c1", "files"),
        not_before=clock.now,
        reason="migrated",
    )

    result = await pending.process_due(sd_ops.registry)
    assert (result.failed, result.dropped) == (1, 1)
    doc = await mdb[PENDING_COLLECTION].find_one({"_id": "bad/o/x.wacz"})
    assert doc["lastError"] == "auth_failed" and doc["attempts"] == 1


@pytest.mark.asyncio
async def test_moved_profile_is_scheduled(sd_ops):
    pid = uuid4()
    old = ProfileFile(
        filename="o/profiles/p.tar.gz",
        hash="h",
        size=3,
        storage=StorageRef(name="default"),
    )
    await sd_ops.schedule_moved_profile_delete(old, pid)
    doc = await sd_ops.registry.mdb[PENDING_COLLECTION].find_one({})
    assert doc["_id"] == "default/o/profiles/p.tar.gz"
    assert doc["profileId"] == pid and doc["reason"] == "profile_moved"
    assert FileRef.from_doc(doc["ref"]) == FileRef("profiles", pid, "resource")
    delay = doc["notBefore"] - dt_now()
    assert timedelta(days=6, hours=23) < delay <= timedelta(days=7)

    custom = old.model_copy(update={"storage": StorageRef(name="mine", custom=True)})
    await sd_ops.schedule_moved_profile_delete(custom, pid)
    assert await sd_ops.registry.mdb[PENDING_COLLECTION].count_documents({}) == 1
