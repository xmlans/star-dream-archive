import hashlib
import io
import zipfile

import pytest
import pytest_asyncio

from btrixcloud.sd.file_catalog import FileEntry, FileRef
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.storage_ops_models import StorageOpIn, StorageOpState
from btrixcloud.sd.storage_ops_runner import StorageOpsRunner
from btrixcloud.sd.storage_ops_service import StorageOpsService
from btrixcloud.sd.storage_replicas import ReplicaState, ReplicaStore
from btrixcloud.sd.storage_verify import FileChecks
from test_sd.conftest import get_bytes, put_bytes, register_bucket


def wacz(payload):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("datapackage.json", b"{}")
        archive.writestr("pages/pages.jsonl", b"{}")
        archive.writestr("archive/data.warc", payload)
    return buf.getvalue()


FILES = {
    "o/c1/a.wacz": wacz(b"aaaa" * 100),
    "o/c1/b.wacz": wacz(b"bbbb" * 50),
    "o/c2/c.wacz": wacz(b"cccc" * 25),
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def rec(name, storage="default"):
    data = FILES[name]
    return {
        "filename": name,
        "size": len(data),
        "hash": sha(data),
        "storage": {"name": storage, "custom": False},
    }


@pytest_asyncio.fixture
async def world(sd_ops, s3_bucket, s3_bucket_factory):
    mdb = sd_ops.registry.mdb
    await create_sd_indexes(mdb)
    target = await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "new", target)
    for name, data in FILES.items():
        await put_bytes(s3_bucket, name, data)
    await mdb["crawls"].insert_many(
        [
            {"_id": "c1", "files": [rec("o/c1/a.wacz"), rec("o/c1/b.wacz")]},
            {"_id": "c2", "files": [rec("o/c2/c.wacz")]},
        ]
    )
    service = StorageOpsService(mdb, sd_ops.registry)
    runner = StorageOpsRunner(mdb, sd_ops.registry, sd_ops.sd_settings)
    return sd_ops, service, runner, target


async def buckets_of(mdb):
    out = {}
    async for doc in mdb["crawls"].find({}):
        for f in doc["files"]:
            out[f["filename"]] = f["storage"]["name"]
    return out


MIGRATE = StorageOpIn(type="migrate", source="default", target="new")


@pytest.mark.asyncio
async def test_migration_runs_to_completion(world):
    ops, service, runner, target = world
    op = await service.create(MIGRATE)

    assert await runner.run_slice() == 3
    done = await service.get(op.id)
    assert done.state == StorageOpState.COMPLETE
    assert done.counts.model_dump() == {
        "total": 3,
        "done": 3,
        "failed": 0,
        "skipped": 0,
        "bytes": sum(len(d) for d in FILES.values()),
    }
    assert done.started and done.finished and done.blockedReason is None
    assert set((await buckets_of(ops.registry.mdb)).values()) == {"new"}
    assert await get_bytes(target, "o/c2/c.wacz") == FILES["o/c2/c.wacz"]
    assert "activeKey" not in await service.coll.find_one({"_id": op.id})
    await service.create(MIGRATE)  # a new migration of the source is allowed again


@pytest.mark.asyncio
async def test_pause_resume_and_cancel(world):
    ops, service, runner, _ = world
    op = await service.create(MIGRATE)

    # already past its budget: one crawl document, then stop
    assert await runner.run_slice(budget_seconds=-1) == 2
    first = await service.get(op.id)
    assert first.state == StorageOpState.RUNNING and first.counts.done == 2

    await service.pause(op.id)
    assert await runner.run_slice() == 0
    assert (await buckets_of(ops.registry.mdb))["o/c2/c.wacz"] == "default"

    await service.resume(op.id)
    assert await runner.run_slice() == 1
    done = await service.get(op.id)
    assert done.state == StorageOpState.COMPLETE
    assert (done.counts.total, done.counts.done) == (3, 3)

    other = await service.create(
        StorageOpIn(type="migrate", source="new", target="default")
    )
    assert await runner.run_slice(budget_seconds=-1) == 2
    await service.cancel(other.id)
    assert await runner.run_slice() == 0
    assert (await service.get(other.id)).state == StorageOpState.CANCELED
    assert (await buckets_of(ops.registry.mdb))["o/c2/c.wacz"] == "new"


@pytest.mark.asyncio
async def test_blocked_until_target_is_usable(world):
    ops, service, runner, _ = world
    registry = ops.registry
    op = await service.create(MIGRATE)
    await registry.coll.update_one({"_id": "new"}, {"$set": {"health": "failed"}})

    assert await runner.run_slice() == 0
    blocked = await service.get(op.id)
    assert (blocked.state, blocked.blockedReason) == ("running", "target_unavailable")
    assert blocked.counts.total == 3

    await registry.coll.update_one({"_id": "default"}, {"$set": {"health": "failed"}})
    await runner.run_slice()
    assert (await service.get(op.id)).blockedReason == "source_failed"

    await registry.coll.update_many({}, {"$set": {"health": "ok"}})
    assert await runner.run_slice() == 3
    finished = await service.get(op.id)
    assert finished.state == "complete" and finished.blockedReason is None


@pytest.mark.asyncio
async def test_verify_pool_bucket(world, s3_bucket):
    ops, service, runner, _ = world
    mdb = ops.registry.mdb
    await put_bytes(s3_bucket, "o/c1/b.wacz", b"x" * len(FILES["o/c1/b.wacz"]))
    await mdb["crawls"].update_one(
        {"_id": "c2"}, {"$set": {"files.0.filename": "o/c2/missing.wacz"}}
    )

    quick = await service.create(
        StorageOpIn(type="verify", source="default", kind="quick")
    )
    deep = await service.create(
        StorageOpIn(type="verify", source="default", kind="deep")
    )
    await runner.run_slice()

    quick_done = await service.get(quick.id)
    assert quick_done.state == StorageOpState.FAILED
    assert (quick_done.counts.done, quick_done.counts.failed) == (2, 1)
    assert [(e.filename, e.error) for e in quick_done.errors] == [
        ("o/c2/missing.wacz", "object_missing")
    ]
    deep_done = await service.get(deep.id)
    assert deep_done.counts.failed == 2  # bit rot in b.wacz, c2 missing
    assert deep_done.counts.bytes == len(FILES["o/c1/a.wacz"]) + len(
        FILES["o/c1/b.wacz"]
    )

    failed, total = await FileChecks(mdb).failed("default")
    assert total == 3
    assert {(f.filename, f.kind, f.error) for f in failed} == {
        ("o/c2/missing.wacz", "quick", "object_missing"),
        ("o/c2/missing.wacz", "deep", "object_missing"),
        ("o/c1/b.wacz", "deep", "sha256_mismatch"),
    }


@pytest.mark.asyncio
async def test_verify_replica_bucket(world, s3_bucket_factory):
    ops, service, runner, _ = world
    mdb = ops.registry.mdb
    rep = await s3_bucket_factory()
    await register_bucket(ops.registry, "rep", rep, role="replica")
    replicas = ReplicaStore(mdb)
    for name, data in FILES.items():
        await put_bytes(rep, name, data if name != "o/c1/a.wacz" else b"!" * len(data))
        crawl_id = name.split("/")[1]
        entry = FileEntry(
            FileRef("crawls", crawl_id, "files"),
            None,
            name,
            len(data),
            sha(data),
            "default",
        )
        await replicas.record(entry, "rep", state=ReplicaState.COPIED)

    op = await service.create(StorageOpIn(type="verify", source="rep", kind="deep"))
    await runner.run_slice()

    done = await service.get(op.id)
    assert (done.counts.total, done.counts.done, done.counts.failed) == (3, 2, 1)
    states = {
        r.filename: (r.state, r.error)
        for r in await replicas.in_storage("rep", after=None, oid=None, limit=10)
    }
    assert states["o/c1/a.wacz"] == (ReplicaState.FAILED, "sha256_mismatch")
    assert states["o/c1/b.wacz"] == (ReplicaState.VERIFIED, None)
    failed, _ = await FileChecks(mdb).failed("rep")
    assert [f.filename for f in failed] == ["o/c1/a.wacz"]

    # A failed check must never teach the verifier to trust the corrupt bytes.
    again = await service.create(StorageOpIn(type="verify", source="rep", kind="deep"))
    await runner.run_slice()
    assert (await service.get(again.id)).counts.failed == 1
    assert await replicas.verified_for(["o/c1/a.wacz"]) == {}

    await put_bytes(rep, "o/c1/a.wacz", FILES["o/c1/a.wacz"])
    repaired = await service.create(
        StorageOpIn(type="verify", source="rep", kind="deep")
    )
    await runner.run_slice()
    assert (await service.get(repaired.id)).counts.failed == 0
    assert await replicas.verified_for(["o/c1/a.wacz"]) == {"o/c1/a.wacz": ["rep"]}

    await mdb["crawls"].update_one({"_id": "c1"}, {"$unset": {"files.0.hash": ""}})
    for _ in range(2):
        unknown = await service.create(
            StorageOpIn(type="verify", source="rep", kind="deep")
        )
        await runner.run_slice()
        assert (await service.get(unknown.id)).counts.failed == 1
        assert await replicas.verified_for(["o/c1/a.wacz"]) == {}
        assert (await replicas.for_filename("o/c1/a.wacz"))[0].error == "hash_unknown"


@pytest.mark.asyncio
async def test_stale_worker_cannot_double_count_or_finish(world):
    from btrixcloud.sd.storage_migrate import UnitOutcome, UnitResult

    _, service, runner, _ = world
    queued = await service.create(MIGRATE)
    current = await runner._start(await service.get_op(queued.id))
    stale = current.model_copy(deep=True)
    result = [("one", UnitResult(UnitOutcome.DONE, bytes=3))]
    assert await runner._save(current, {"key": "one"}, result) == "running"
    assert await runner._save(stale, {"key": "old"}, result) is None
    await runner._finish(stale)
    doc = await service.get_op(queued.id)
    assert doc.state == "running" and doc.cursor == {"key": "one"}
    assert (doc.counts.done, doc.counts.bytes) == (1, 3)
    await service.cancel(doc.id)
    assert await runner._save(current, {"key": "two"}, result) is None
    assert (await service.get(doc.id)).counts.done == 1
