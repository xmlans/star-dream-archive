from datetime import timedelta

import pytest
from fastapi import HTTPException

from btrixcloud.models import StorageRef
from btrixcloud.sd.storage_inflight import (
    DELETE_MARK_STALE,
    INFLIGHT_COLLECTION,
    WRITE_GRACE,
    InflightWrites,
)
from btrixcloud.sd.storage_models import StorageBackendIn
from btrixcloud.sd.storage_registry import StorageRegistryError
from btrixcloud.sd.storage_select import StorageSelectionError
from btrixcloud.utils import dt_now


class Clock:
    def __init__(self):
        self.now = dt_now()

    def __call__(self):
        return self.now


async def bucket(registry, storage_id="x"):
    await registry.create(
        StorageBackendIn(
            name=storage_id,
            endpointUrl="https://s3.test/",
            bucket="bucket-" + storage_id,
            accessKey="AKIAEXAMPLEKEY1234",
            secretKey="SECRETEXAMPLEVALUE5678",
        ),
        storage_id=storage_id,
    )


@pytest.mark.asyncio
async def test_registration_and_grace(registry):
    await bucket(registry)
    clock = Clock()
    inflight = InflightWrites(registry.mdb, clock=clock)
    assert not await inflight.busy("x")
    async with inflight.writing("x"):
        assert await inflight.busy("x")
    assert await inflight.busy("x")  # the caller writes its file record now
    clock.now += WRITE_GRACE + timedelta(seconds=1)
    assert not await inflight.busy("x")
    assert await registry.mdb[INFLIGHT_COLLECTION].count_documents({}) == 1


@pytest.mark.asyncio
async def test_upload_refused_while_a_delete_is_running(registry):
    await bucket(registry)
    clock = Clock()
    inflight = InflightWrites(registry.mdb, clock=clock)
    await registry.coll.update_one({"_id": "x"}, {"$set": {"deletingAt": clock.now}})
    with pytest.raises(StorageSelectionError, match="storage_unavailable"):
        async with inflight.writing("x"):
            pass
    assert await registry.mdb[INFLIGHT_COLLECTION].count_documents({}) == 0
    with pytest.raises(StorageSelectionError):
        async with inflight.writing("gone"):
            pass

    clock.now += DELETE_MARK_STALE + timedelta(seconds=1)  # the delete died
    async with inflight.writing("x"):
        pass


@pytest.mark.asyncio
async def test_delete_refused_during_upload(registry):
    await bucket(registry)
    async with InflightWrites(registry.mdb).writing("x"):
        with pytest.raises(StorageRegistryError) as err:
            await registry.delete("x")
        assert err.value.code == "storage_in_use"
    doc = await registry.coll.find_one({"_id": "x"})
    assert doc is not None and "deletingAt" not in doc  # mark taken back


@pytest.mark.asyncio
async def test_delete_with_marks(registry):
    await bucket(registry, "x")
    await bucket(registry, "y")
    await registry.coll.update_one({"_id": "x"}, {"$set": {"deletingAt": dt_now()}})
    with pytest.raises(StorageRegistryError) as err:
        await registry.delete("x")  # another delete is running
    assert err.value.code == "storage_in_use"

    stale = dt_now() - DELETE_MARK_STALE - timedelta(seconds=1)
    await registry.coll.update_one({"_id": "x"}, {"$set": {"deletingAt": stale}})
    await registry.delete("x")
    await registry.delete("y")
    assert await registry.coll.count_documents({}) == 0
    assert registry.get_cached_backend("y") is None


@pytest.mark.asyncio
async def test_storage_ops_uploads_register(sd_ops, sd_org):
    ref = StorageRef(name="default")
    await sd_ops.do_upload_single(sd_org, "o/seed.txt", b"https://example.com/", ref)
    assert await sd_ops.inflight.busy("default")

    await sd_ops.registry.coll.update_one(
        {"_id": "default"}, {"$set": {"deletingAt": dt_now()}}
    )
    with pytest.raises(HTTPException) as err:
        await sd_ops.do_upload_single(sd_org, "o/two.txt", b"x", ref)
    assert (err.value.status_code, err.value.detail) == (400, "storage_unavailable")

    async def chunks():
        yield b"x" * 10

    with pytest.raises(HTTPException):
        await sd_ops.do_upload_multipart(
            sd_org, "o/three.txt", chunks(), 5 * 1024 * 1024, None, ref
        )


@pytest.mark.asyncio
async def test_old_delete_cannot_remove_new_generation(registry, monkeypatch):
    await bucket(registry)
    original = registry.ensure_deletable

    async def replace_mark(storage_id):
        await original(storage_id)
        await registry.coll.update_one(
            {"_id": storage_id, "deletingAt": {"$exists": True}},
            {"$set": {"deletingAt": dt_now() + timedelta(seconds=1)}},
        )

    monkeypatch.setattr(registry, "ensure_deletable", replace_mark)
    with pytest.raises(StorageRegistryError, match="storage_in_use"):
        await registry.delete("x")
    assert await registry.coll.find_one({"_id": "x"}) is not None
