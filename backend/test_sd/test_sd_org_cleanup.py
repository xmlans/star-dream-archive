from datetime import timedelta
from uuid import uuid4

import pytest

from btrixcloud.sd.storage_org_cleanup import (
    ORG_CLEANUP_COLLECTION,
    ORG_CLEANUP_DELAY,
    RETRY_AFTER,
    OrgPrefixCleanup,
)
from btrixcloud.utils import dt_now
from test_sd.conftest import get_bytes, put_bytes, register_bucket


class Clock:
    def __init__(self):
        self.now = dt_now()

    def __call__(self):
        return self.now


@pytest.mark.asyncio
async def test_prefix_deleted_in_every_bucket(sd_ops, s3_bucket, s3_bucket_factory):
    mdb = sd_ops.registry.mdb
    other = await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "other", other, prefix="sub/")
    oid, keep = uuid4(), uuid4()
    await mdb["organizations"].insert_one({"_id": oid})
    await put_bytes(s3_bucket, f"{oid}/c1/a.wacz", b"x")
    await put_bytes(s3_bucket, f"{oid}/logs/l.log", b"x")
    await put_bytes(other, f"sub/{oid}/c2/b.wacz", b"x")
    await put_bytes(s3_bucket, f"{keep}/c3/c.wacz", b"x")
    clock = Clock()
    cleanup = OrgPrefixCleanup(mdb, clock=clock)

    await cleanup.schedule(oid)
    assert await cleanup.run_due(sd_ops.registry) == 0  # not due yet

    clock.now += ORG_CLEANUP_DELAY
    assert await cleanup.run_due(sd_ops.registry) == 0  # org still exists
    doc = await mdb[ORG_CLEANUP_COLLECTION].find_one({"_id": oid})
    assert doc["notBefore"] == clock.now + RETRY_AFTER

    await mdb["organizations"].delete_one({"_id": oid})
    clock.now += RETRY_AFTER
    assert await cleanup.run_due(sd_ops.registry) == 2
    assert await get_bytes(s3_bucket, f"{oid}/c1/a.wacz") is None
    assert await get_bytes(s3_bucket, f"{oid}/logs/l.log") is None
    assert await get_bytes(other, f"sub/{oid}/c2/b.wacz") is None
    assert await get_bytes(s3_bucket, f"{keep}/c3/c.wacz") == b"x"
    assert await mdb[ORG_CLEANUP_COLLECTION].count_documents({}) == 0
    audit = await mdb["sd_audit_log"].find_one({"action": "org.storage_cleanup"})
    assert audit["target"] == str(oid)


@pytest.mark.asyncio
async def test_failed_bucket_is_retried(sd_ops, s3_bucket, s3_bucket_factory):
    mdb = sd_ops.registry.mdb
    other = await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "other", other)
    await sd_ops.registry.coll.update_one(
        {"_id": "other"}, {"$set": {"health": "failed"}}
    )
    await sd_ops.registry.refresh()  # the worker job refreshes before each round
    oid = uuid4()
    await put_bytes(other, f"{oid}/a.wacz", b"x")
    clock = Clock()
    cleanup = OrgPrefixCleanup(mdb, clock=clock)
    await cleanup.schedule(oid)
    clock.now += ORG_CLEANUP_DELAY

    assert await cleanup.run_due(sd_ops.registry) == 1  # only "default"
    doc = await mdb[ORG_CLEANUP_COLLECTION].find_one({"_id": oid})
    assert doc["done"] == ["default"]

    await sd_ops.registry.coll.update_one({"_id": "other"}, {"$set": {"health": "ok"}})
    await sd_ops.registry.refresh()
    clock.now += RETRY_AFTER
    assert await cleanup.run_due(sd_ops.registry) == 1  # "default" not redone
    assert await get_bytes(other, f"{oid}/a.wacz") is None
    assert await mdb[ORG_CLEANUP_COLLECTION].count_documents({}) == 0


@pytest.mark.asyncio
async def test_storage_ops_schedules(sd_ops):
    oid = uuid4()
    await sd_ops.schedule_org_prefix_cleanup(oid)
    doc = await sd_ops.registry.mdb[ORG_CLEANUP_COLLECTION].find_one({"_id": oid})
    assert doc["done"] == [] and doc["notBefore"] > dt_now() + timedelta(minutes=50)


@pytest.mark.asyncio
async def test_delayed_cleanup_cannot_remove_new_schedule(sd_ops, monkeypatch):
    from btrixcloud.sd import storage_org_cleanup

    clock = Clock()
    cleanup = OrgPrefixCleanup(sd_ops.registry.mdb, clock=clock)
    oid = uuid4()
    await cleanup.schedule(oid)
    clock.now += ORG_CLEANUP_DELAY

    async def reschedule(_storage, prefix):
        assert prefix == f"{oid}/"
        await cleanup.schedule(oid)
        return 0

    monkeypatch.setattr(storage_org_cleanup, "delete_prefix", reschedule)
    await cleanup.run_due(sd_ops.registry)
    doc = await cleanup.coll.find_one({"_id": oid})
    assert doc is not None and doc["done"] == []
    assert doc["notBefore"] == clock.now + ORG_CLEANUP_DELAY


@pytest.mark.asyncio
async def test_only_one_worker_claims_due_prefix(sd_ops, monkeypatch):
    from btrixcloud.sd import storage_org_cleanup

    clock = Clock()
    cleanup = OrgPrefixCleanup(sd_ops.registry.mdb, clock=clock)
    await cleanup.schedule(uuid4())
    clock.now += ORG_CLEANUP_DELAY
    calls = []

    async def race(_storage, prefix):
        calls.append(prefix)
        if len(calls) == 1:
            await cleanup.run_due(sd_ops.registry)
        return 0

    monkeypatch.setattr(storage_org_cleanup, "delete_prefix", race)
    assert await cleanup.run_due(sd_ops.registry) == 1
    assert len(calls) == 1
