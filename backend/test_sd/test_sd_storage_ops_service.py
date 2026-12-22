from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.storage_models import StorageBackendIn
from btrixcloud.sd.storage_ops_models import (
    OPS_COLLECTION,
    StorageOpIn,
    StorageOpState,
)
from btrixcloud.sd.storage_ops_service import StorageOpsService
from btrixcloud.sd.storage_registry import StorageRegistryError
from btrixcloud.utils import dt_now

ADMIN = SimpleNamespace(id=uuid4(), email="admin@example.com")


class Ticker:
    """A clock one second further on every call (stable sort order)."""

    def __init__(self):
        self.now = dt_now()

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


async def bucket(registry, storage_id, **extra):
    data = {
        "name": storage_id,
        "endpointUrl": "https://s3.test/",
        "bucket": "bucket-" + storage_id,
        "accessKey": "AKIAEXAMPLEKEY1234",
        "secretKey": "SECRETEXAMPLEVALUE5678",
        **extra,
    }
    await registry.create(StorageBackendIn(**data), storage_id=storage_id)


@pytest_asyncio.fixture
async def service(registry):
    for storage_id, extra in (
        ("a", {}),
        ("b", {}),
        ("ro", {"status": "readonly"}),
        ("off", {"status": "disabled"}),
        ("rep", {"role": "replica"}),
    ):
        await bucket(registry, storage_id, **extra)
    await create_sd_indexes(registry.mdb)  # the activeKey unique index
    return StorageOpsService(registry.mdb, registry, clock=Ticker())


def migrate(source="a", target="b", **extra):
    return StorageOpIn(type="migrate", source=source, target=target, **extra)


def verify(source="a", kind="quick", **extra):
    return StorageOpIn(type="verify", source=source, kind=kind, **extra)


async def code_of(coro):
    with pytest.raises(StorageRegistryError) as err:
        await coro
    return err.value.code, err.value.status


@pytest.mark.asyncio
async def test_create_migration(service):
    op = await service.create(migrate(), ADMIN)
    assert (op.type, op.source, op.target, op.state) == ("migrate", "a", "b", "queued")
    assert op.deleteSourceAfterDays == 7 and op.kind is None
    assert op.createdBy == "admin@example.com" and op.trigger == "manual"
    assert op.counts.total == 0 and op.errors == []
    doc = await service.coll.find_one({"_id": op.id})
    assert doc["activeKey"] == "migrate:a"
    audit = await service.mdb["sd_audit_log"].find_one({"action": "storage_op.create"})
    assert audit["target"] == str(op.id)

    custom = await service.create(migrate("ro", "b", deleteSourceAfterDays=0))
    assert custom.deleteSourceAfterDays == 0


@pytest.mark.asyncio
async def test_create_errors(service):
    assert await code_of(service.create(migrate("nope"))) == ("storage_not_found", 404)
    assert await code_of(service.create(migrate("a", "nope"))) == (
        "storage_not_found",
        404,
    )
    assert await code_of(service.create(migrate(target=None))) == (
        "storage_op_target_required",
        400,
    )
    assert await code_of(service.create(migrate("a", "a"))) == (
        "storage_op_same_storage",
        400,
    )
    assert await code_of(service.create(migrate("rep", "b"))) == (
        "storage_op_replica_source",
        400,
    )
    for target in ("ro", "off", "rep"):
        assert await code_of(service.create(migrate("a", target))) == (
            "storage_target_not_writable",
            400,
        )
    await service.registry.coll.update_one({"_id": "b"}, {"$set": {"health": "failed"}})
    assert (await code_of(service.create(migrate())))[
        0
    ] == "storage_target_not_writable"
    assert await code_of(service.create(verify(kind=None))) == (
        "storage_op_kind_required",
        400,
    )
    assert await code_of(service.create(verify(target="b"))) == (
        "storage_op_target_not_allowed",
        400,
    )
    assert await code_of(service.create(migrate("a", "ro", orgId=uuid4()))) == (
        "org_not_found",
        404,
    )


@pytest.mark.asyncio
async def test_one_active_op_per_source_and_kind(service):
    first = await service.create(migrate())
    assert await code_of(service.create(migrate())) == ("storage_op_conflict", 409)
    await service.create(verify("a", "quick"))
    await service.create(verify("a", "deep"))  # another kind is fine
    assert (await code_of(service.create(verify("a", "quick"))))[1] == 409

    await service.cancel(first.id)
    again = await service.create(migrate())
    assert again.id != first.id


@pytest.mark.asyncio
async def test_state_changes(service):
    op = await service.create(migrate(), ADMIN)
    assert (await service.pause(op.id, ADMIN)).state == StorageOpState.PAUSED
    assert await code_of(service.pause(op.id)) == ("storage_op_bad_state", 400)
    assert (await service.resume(op.id)).state == StorageOpState.QUEUED
    assert await code_of(service.resume(op.id)) == ("storage_op_bad_state", 400)
    canceled = await service.cancel(op.id)
    assert canceled.state == StorageOpState.CANCELED and canceled.finished
    doc = await service.coll.find_one({"_id": op.id})
    assert "activeKey" not in doc
    assert await code_of(service.cancel(op.id)) == ("storage_op_bad_state", 400)
    assert await code_of(service.pause(uuid4())) == ("storage_op_not_found", 404)
    actions = [
        d["action"]
        async for d in service.mdb["sd_audit_log"].find(
            {"action": {"$regex": "^storage_op"}}
        )
    ]
    assert sorted(actions) == [
        "storage_op.cancel",
        "storage_op.create",
        "storage_op.pause",
        "storage_op.resume",
    ]


@pytest.mark.asyncio
async def test_list_and_get(service):
    one = await service.create(migrate())
    two = await service.create(verify("b", "deep"))
    three = await service.create(verify("ro", "quick"))
    await service.cancel(three.id)

    items, total = await service.list()
    assert total == 3 and [i.id for i in items] == [three.id, two.id, one.id]
    items, total = await service.list(storage_id="b")
    assert total == 2 and {i.id for i in items} == {one.id, two.id}
    items, total = await service.list(state=StorageOpState.CANCELED)
    assert [i.id for i in items] == [three.id]
    items, total = await service.list(page=2, page_size=2)
    assert total == 3 and [i.id for i in items] == [one.id]

    assert (await service.get(two.id)).kind == "deep"
    assert await code_of(service.get(uuid4())) == ("storage_op_not_found", 404)
    assert "cursor" not in (await service.get(one.id)).model_dump()


@pytest.mark.asyncio
async def test_schedule_quick_checks(service):
    await service.registry.coll.update_one({"_id": "b"}, {"$set": {"health": "failed"}})
    created = await service.schedule_quick_checks()
    ops = [await service.get(op_id) for op_id in created]
    assert sorted(op.source for op in ops) == ["a", "rep", "ro"]
    assert all(op.trigger == "schedule" and op.kind == "quick" for op in ops)
    assert await service.schedule_quick_checks() == []  # still queued
    assert await service.mdb[OPS_COLLECTION].count_documents({}) == 3
