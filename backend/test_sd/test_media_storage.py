"""Media adapter tests, with an optional local MongoDB/MinIO round trip."""

import asyncio
import hashlib
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pymongo.errors import DuplicateKeyError

from btrixcloud.models import StorageRef
from btrixcloud.sd import storage_io
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.media_storage import (
    MEDIA_FILES,
    MediaIngestCancelled,
    MediaStorage,
    MediaStorageError,
)
from btrixcloud.sd.storage_registry import StorageRegistryError
from btrixcloud.sd.storage_replication import Replicator
from test_sd.conftest import get_bytes, register_bucket

pytestmark = pytest.mark.asyncio
DATA = b"0123456789"
SHA = hashlib.sha256(DATA).hexdigest()


@pytest.fixture
def fake(monkeypatch):
    client = AsyncMock()
    client.create_multipart_upload.return_value = {"UploadId": "upload"}
    client.upload_part.return_value = {"ETag": "etag"}

    @asynccontextmanager
    async def s3(storage):
        assert storage == "backend"
        yield client, "bucket", "prefix/"

    monkeypatch.setattr(storage_io, "s3_client", s3)
    check = AsyncMock(return_value=storage_io.ObjectDigest(len(DATA), SHA))
    monkeypatch.setattr(storage_io, "hash_object", check)
    ops = MagicMock()
    ref = StorageRef(name="pool")
    ops.select_storage_ref = AsyncMock(return_value=ref)
    ops.registry.get_s3_storage.return_value = "backend"
    ops.registry.require_writable = AsyncMock()
    ops.registry.get = AsyncMock(
        return_value=SimpleNamespace(usedBytes=0, quotaBytes=0)
    )
    ops.inc_storage_usage = AsyncMock()
    ops.pending_deletes.schedule = AsyncMock()
    org = SimpleNamespace(id=uuid4())
    files = AsyncMock()
    db = {MEDIA_FILES: files, "organizations": AsyncMock()}
    adapter = MediaStorage(db, ops)
    return SimpleNamespace(
        api=adapter, client=client, files=files, ops=ops, ref=ref, org=org, check=check
    )


async def ingest(fake, data=DATA, size=len(DATA), sha=SHA, kind="ebook"):
    return await fake.api.ingest(fake.org, kind, BytesIO(data), size=size, sha256=sha)


async def test_ingest_unique_keys_and_metering(fake):
    first = await ingest(fake, sha="sha256:" + SHA.upper())
    second = await ingest(fake, kind="audiobook")
    assert first != second
    fake.ops.select_storage_ref.assert_awaited_with(fake.org, "upload")
    assert fake.ops.inc_storage_usage.await_count == 2
    fake.ops.inc_storage_usage.assert_awaited_with(fake.ref, 10, 1)
    item = fake.files.insert_one.await_args.args[0]
    assert item["kind"] == "audiobook"
    assert item["filename"] == f"{fake.org.id}/media/{second.hex}"
    assert item["storage"] == {"name": "pool", "custom": False}
    assert item["hash"] == SHA and item["size"] == 10
    assert "access" not in item
    assert fake.client.complete_multipart_upload.await_count == 2
    fake.ops.pending_deletes.schedule.assert_not_awaited()


async def test_format_is_stored_on_initial_insert(fake):
    await fake.api.ingest(
        fake.org, "ebook", BytesIO(DATA), size=10, sha256=SHA, media_format="epub"
    )
    assert fake.files.insert_one.await_args.args[0]["format"] == "epub"
    with pytest.raises(MediaStorageError, match="invalid_media"):
        await fake.api.ingest(
            fake.org, "ebook", BytesIO(DATA), size=10, sha256=SHA, media_format="m4b"
        )


@pytest.mark.parametrize("params", [{"size": 0}, {"sha": "no"}, {"kind": "video"}])
async def test_invalid_manifest_never_writes(fake, params):
    with pytest.raises(MediaStorageError, match="invalid_media"):
        await ingest(fake, **params)
    fake.client.create_multipart_upload.assert_not_awaited()


async def test_capacity_check_before_s3(fake):
    fake.ops.registry.get.return_value = SimpleNamespace(usedBytes=91, quotaBytes=100)
    with pytest.raises(MediaStorageError, match="storage_full"):
        await ingest(fake)
    fake.client.create_multipart_upload.assert_not_awaited()


@pytest.mark.parametrize("data", [b"", DATA + b"1", b"X" * 10])
async def test_incomplete_or_corrupt_input_aborts_multipart(fake, data):
    with pytest.raises(MediaStorageError, match="integrity_error"):
        await ingest(fake, data)
    fake.client.abort_multipart_upload.assert_awaited_once()
    fake.client.complete_multipart_upload.assert_not_awaited()
    fake.files.insert_one.assert_not_awaited()
    fake.ops.inc_storage_usage.assert_not_awaited()


async def test_readback_mismatch_schedules_only_failed_key(fake):
    fake.check.return_value = storage_io.ObjectDigest(10, "0" * 64)
    with pytest.raises(MediaStorageError, match="integrity_error"):
        await ingest(fake)
    call = fake.ops.pending_deletes.schedule.await_args
    assert call.args == ("pool", fake.check.await_args.args[1])
    assert call.kwargs["ref"].collection == MEDIA_FILES
    fake.files.insert_one.assert_not_awaited()


async def test_cancel_upload_aborts_and_propagates(fake):
    fake.client.upload_part.side_effect = asyncio.CancelledError
    with pytest.raises(MediaIngestCancelled):
        await ingest(fake)
    fake.client.abort_multipart_upload.assert_awaited_once()
    fake.files.insert_one.assert_not_awaited()


async def test_cancellation_during_insert_is_uncertain(fake):
    fake.files.insert_one.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError) as error:
        await ingest(fake)
    assert not isinstance(error.value, MediaIngestCancelled)
    fake.ops.pending_deletes.schedule.assert_not_awaited()


@pytest.mark.parametrize(
    "conflict, winner, expected",
    [
        ("content", "other", "duplicate_media"),
        ("content", "missing", "ingest_uncertain"),
        ("content", "same", "ingest_uncertain"),
        ("filename", "other", "ingest_uncertain"),
    ],
)
async def test_unique_conflict_cleans_only_losing_object(
    fake, conflict, winner, expected
):
    def collision(doc):
        fake.files.find_one.return_value = {
            "other": {"_id": uuid4(), "filename": "another-object"},
            "same": {"_id": doc["_id"], "filename": doc["filename"]},
            "missing": None,
        }[winner]
        index = (
            {"oid": 1, "format": 1, "hash": 1}
            if conflict == "content"
            else {"filename": 1}
        )
        raise DuplicateKeyError("duplicate", 11000, {"keyPattern": index})

    fake.files.insert_one.side_effect = collision
    with pytest.raises(MediaStorageError, match=expected):
        await fake.api.ingest(
            fake.org, "ebook", BytesIO(DATA), size=10, sha256=SHA, media_format="pdf"
        )
    if expected == "duplicate_media":
        fake.files.find_one.assert_awaited_with(
            {"oid": fake.org.id, "format": "pdf", "hash": SHA}, {"filename": 1}
        )
        assert fake.ops.pending_deletes.schedule.await_args.args == (
            "pool",
            fake.check.await_args.args[1],
        )
    else:
        fake.ops.pending_deletes.schedule.assert_not_awaited()
    fake.ops.inc_storage_usage.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", [TimeoutError, StorageRegistryError("storage_full")]
)
async def test_unknown_mongo_result_never_deletes_possible_commit(fake, failure):
    fake.files.insert_one.side_effect = failure
    with pytest.raises(MediaStorageError, match="ingest_uncertain"):
        await ingest(fake)
    fake.ops.pending_deletes.schedule.assert_not_awaited()
    fake.client.delete_object.assert_not_awaited()


def fake_range(fake, *, payload=DATA, content_range="bytes 0-9/10"):
    ident = uuid4()
    name = f"{fake.org.id}/media/{ident.hex}"
    fake.files.find_one.return_value = {
        "filename": name,
        "storage": fake.ref.model_dump(),
        "size": 10,
        "hash": SHA,
    }
    fake.ops.sign_storage_refs = AsyncMock(return_value={name: fake.ref})
    body = MagicMock()

    async def chunks(_):
        yield payload[:4]
        yield payload[4:]

    body.iter_chunks = chunks
    fake.client.get_object.return_value = {
        "Body": body,
        "ContentLength": 10,
        "ContentRange": content_range,
    }
    return ident, body


@pytest.mark.parametrize("bounds", [(-1, 0), (0, 10), (8, 7), (False, 1)])
async def test_invalid_ranges_rejected_before_read(fake, bounds):
    ident, _ = fake_range(fake)
    with pytest.raises(MediaStorageError, match="invalid_range"):
        async with fake.api.open_range(fake.org.id, ident, *bounds):
            pytest.fail()
    fake.client.get_object.assert_not_awaited()


@pytest.mark.parametrize(
    "params",
    [
        {"payload": DATA[:-1]},
        {"payload": b"x" * 10},
        {"payload": DATA + b"x"},
        {"content_range": None},
    ],
)
async def test_invalid_backend_range_or_corruption(fake, params):
    ident, body = fake_range(fake, **params)
    with pytest.raises(MediaStorageError, match="integrity_error"):
        async with fake.api.open_range(fake.org.id, ident, 0, 9) as stream:
            _ = [chunk async for chunk in stream]
    body.__aexit__.assert_awaited_once()


async def test_reader_disconnect_closes_upstream(fake):
    ident, body = fake_range(fake)
    with pytest.raises(asyncio.CancelledError):
        async with fake.api.open_range(fake.org.id, ident, 0, 9) as stream:
            assert await anext(stream) == DATA[:4]
            raise asyncio.CancelledError
    body.__aexit__.assert_awaited_once()


async def test_local_media_replication_and_range_fallback(
    mdb, sd_ops, sd_org, s3_bucket, s3_bucket_factory
):
    await create_sd_indexes(mdb)
    replica = await s3_bucket_factory()
    await register_bucket(sd_ops.registry, "media-mirror", replica, role="replica")
    await sd_ops.registry.refresh()
    await sd_ops.sd_settings.update_system({"storage": {"replicaCount": 1}})
    adapter = MediaStorage(mdb, sd_ops)
    results = await asyncio.gather(
        *(
            adapter.ingest(
                sd_org,
                "audiobook",
                BytesIO(DATA),
                size=10,
                sha256=SHA,
                media_format="mp3",
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    failures = [r for r in results if isinstance(r, MediaStorageError)]
    assert [r.code for r in failures] == ["duplicate_media"], results
    (ident,) = (r for r in results if not isinstance(r, BaseException))
    filename = f"{sd_org.id}/media/{ident.hex}"
    queued = await sd_ops.pending_deletes.coll.find({}).to_list(length=2)
    assert len(queued) == 1 and queued[0]["filename"] != filename
    assert (await sd_ops.registry.get("default")).usedBytes == len(DATA)
    assert await get_bytes(s3_bucket, filename) == DATA
    async with adapter.open_range(sd_org.id, ident, 0, 9) as stream:
        assert b"".join([chunk async for chunk in stream]) == DATA
    with pytest.raises(MediaStorageError, match="media_not_found"):
        async with adapter.open_range(uuid4(), ident, 0, 9):
            pytest.fail()
    stats = await Replicator(mdb, sd_ops.registry, sd_ops.sd_settings).run_slice()
    assert stats.copied == 1
    assert await get_bytes(replica, filename) == DATA
    await sd_ops.registry.coll.update_one(
        {"_id": "default"}, {"$set": {"health": "failed"}}
    )
    await sd_ops.registry.refresh()
    async with adapter.open_range(sd_org.id, ident, 2, 5) as stream:
        assert b"".join([chunk async for chunk in stream]) == DATA[2:6]
