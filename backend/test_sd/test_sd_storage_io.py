import asyncio
import hashlib
import io
import os
import zipfile

import pytest

from btrixcloud.sd import storage_io
from btrixcloud.sd.storage_io import (
    MIB,
    ObjectDigest,
    RateLimiter,
    StorageIOError,
    copy_object,
    delete_object,
    delete_prefix,
    describe_error,
    hash_object,
    head_size,
    normalize_sha256,
    part_size_for,
    split_storage,
    wacz_problem,
)
from test_sd.conftest import get_bytes, put_bytes, s3_client, s3_storage

DIGEST = "ab" * 32


def test_normalize_sha256():
    assert normalize_sha256(DIGEST) == DIGEST
    assert normalize_sha256("sha256:" + DIGEST.upper()) == DIGEST
    assert normalize_sha256("md5:abc") is None
    assert normalize_sha256("") is None
    assert normalize_sha256(None) is None


def test_split_storage(s3_bucket):
    endpoint, bucket, prefix = split_storage(s3_storage(s3_bucket, "a/b/"))
    assert endpoint == s3_bucket.endpoint_url.rstrip("/")
    assert (bucket, prefix) == (s3_bucket.bucket, "a/b/")


def test_part_size_for():
    assert part_size_for(10 * MIB) == 8 * MIB
    # 100 GiB / 9000 parts = 11.4 MiB -> 12 MiB parts
    assert part_size_for(100 * 1024 * MIB) == 12 * MIB


@pytest.mark.asyncio
async def test_rate_limiter_sleeps_when_ahead():
    now = [0.0]
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(100, clock=lambda: now[0], sleep=sleep)
    await limiter.consume(50)  # 0.5 s worth at t=0
    await limiter.consume(50)  # 1.0 s worth at t=0.5
    assert slept == [0.5, 0.5]
    unlimited = RateLimiter(0, sleep=sleep)
    await unlimited.consume(10**9)
    assert len(slept) == 2


@pytest.mark.asyncio
async def test_copy_small_object_between_prefixes(s3_bucket, s3_bucket_factory):
    other = await s3_bucket_factory()
    data = os.urandom(3000)
    await put_bytes(s3_bucket, "src/o1/c1/a.wacz", data)

    digest = await copy_object(
        s3_storage(s3_bucket, "src/"), s3_storage(other, "dst/"), "o1/c1/a.wacz"
    )

    assert digest == ObjectDigest(3000, hashlib.sha256(data).hexdigest())
    assert await get_bytes(other, "dst/o1/c1/a.wacz") == data
    assert await head_size(s3_storage(other, "dst/"), "o1/c1/a.wacz") == 3000
    assert await hash_object(s3_storage(other, "dst/"), "o1/c1/a.wacz") == digest


@pytest.mark.asyncio
async def test_copy_large_object_in_parts(s3_bucket, s3_bucket_factory):
    other = await s3_bucket_factory()
    data = os.urandom(11 * MIB)
    await put_bytes(s3_bucket, "big.wacz", data)
    limiter = RateLimiter(0)

    digest = await copy_object(
        s3_storage(s3_bucket),
        s3_storage(other),
        "big.wacz",
        limiter=limiter,
        part_size=5 * MIB,
    )

    assert digest.size == len(data)
    assert digest.sha256 == hashlib.sha256(data).hexdigest()
    assert await get_bytes(other, "big.wacz") == data


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_or_changed_size_does_not_publish_or_delete(
    s3_bucket, monkeypatch, cancel
):
    await put_bytes(s3_bucket, "src/key", b"x" * (5 * MIB))
    await put_bytes(s3_bucket, "dst/key", b"keep")
    source, target = s3_storage(s3_bucket, "src/"), s3_storage(s3_bucket, "dst/")
    original = storage_io._get

    async def changed(*args):
        response = await original(*args)
        response["ContentLength"] += 1
        return response

    async def cancel_wait(_delay):
        raise asyncio.CancelledError()

    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await copy_object(
                source,
                target,
                "key",
                part_size=5 * MIB,
                limiter=RateLimiter(1, sleep=cancel_wait),
            )
    else:
        monkeypatch.setattr(storage_io, "_get", changed)
        with pytest.raises(StorageIOError, match="source_size_changed"):
            await copy_object(source, target, "key", part_size=5 * MIB)

    assert await get_bytes(s3_bucket, "dst/key") == b"keep"
    async with s3_client() as client:
        assert not (await client.list_multipart_uploads(Bucket=s3_bucket.bucket)).get(
            "Uploads"
        )


@pytest.mark.asyncio
async def test_stale_worker_cannot_delete(s3_bucket, monkeypatch):
    await put_bytes(s3_bucket, "org/key", b"keep")

    def expired():
        raise asyncio.CancelledError("expired")

    monkeypatch.setattr(storage_io, "check_leadership", expired)
    storage = s3_storage(s3_bucket)
    with pytest.raises(asyncio.CancelledError):
        await delete_object(storage, "org/key")
    with pytest.raises(asyncio.CancelledError):
        await delete_prefix(storage, "org/")
    assert await get_bytes(s3_bucket, "org/key") == b"keep"


@pytest.mark.asyncio
async def test_missing_objects(s3_bucket, s3_bucket_factory):
    other = await s3_bucket_factory()
    storage = s3_storage(s3_bucket)
    assert await head_size(storage, "nope") is None
    with pytest.raises(StorageIOError) as err:
        await hash_object(storage, "nope")
    assert describe_error(err.value) == "object_missing"
    with pytest.raises(StorageIOError, match="object_missing"):
        await copy_object(storage, s3_storage(other), "nope")
    await delete_object(storage, "nope")  # deleting nothing is fine


@pytest.mark.asyncio
async def test_missing_bucket_is_not_a_missing_object(s3_bucket):
    storage = s3_storage(s3_bucket)
    gone = storage.model_copy(
        update={
            "endpoint_url": storage.endpoint_url.replace(
                s3_bucket.bucket, "sdtest-none"
            )
        }
    )
    # GET answers NoSuchBucket (HEAD has no body, so it cannot tell)
    with pytest.raises(Exception) as err:
        await hash_object(gone, "x")
    assert describe_error(err.value) == "bucket_not_found"


@pytest.mark.asyncio
async def test_delete_prefix_only_touches_the_prefix(s3_bucket):
    for i in range(5):
        await put_bytes(s3_bucket, f"p/org1/c/{i}.wacz", b"x")
    await put_bytes(s3_bucket, "p/org10/keep.wacz", b"x")
    await put_bytes(s3_bucket, "p/org2/keep.wacz", b"x")

    deleted = await delete_prefix(s3_storage(s3_bucket, "p/"), "org1/", batch=2)

    assert deleted == 5
    assert await get_bytes(s3_bucket, "p/org1/c/0.wacz") is None
    assert await get_bytes(s3_bucket, "p/org10/keep.wacz") == b"x"
    assert await get_bytes(s3_bucket, "p/org2/keep.wacz") == b"x"


def make_zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name in members:
            archive.writestr(name, b"{}")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_wacz_problem(s3_bucket):
    storage = s3_storage(s3_bucket)
    await put_bytes(
        s3_bucket, "good.wacz", make_zip(["datapackage.json", "pages/pages.jsonl"])
    )
    await put_bytes(s3_bucket, "nopages.wacz", make_zip(["datapackage.json"]))
    await put_bytes(s3_bucket, "nodp.wacz", make_zip(["pages/pages.jsonl"]))
    await put_bytes(s3_bucket, "junk.wacz", b"not a zip at all" * 10)

    assert await wacz_problem(storage, "good.wacz") is None
    assert await wacz_problem(storage, "nopages.wacz") == "wacz_invalid:no_pages"
    assert await wacz_problem(storage, "nodp.wacz") == "wacz_invalid:no_datapackage"
    assert await wacz_problem(storage, "junk.wacz") == "wacz_invalid:not_zip"
