import hashlib
import io
import zipfile
from datetime import timedelta

import pytest

from btrixcloud.sd.file_catalog import FileRef
from btrixcloud.sd.storage_io import RateLimiter
from btrixcloud.sd.storage_replicas import REPLICAS_COLLECTION
from btrixcloud.sd.storage_verify import (
    CHECKS_COLLECTION,
    FileCheckKind,
    FileChecks,
    deep_check,
    quick_check,
)
from btrixcloud.utils import dt_now
from test_sd.conftest import put_bytes, s3_storage


def wacz(members=("datapackage.json", "pages/pages.jsonl")):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name in members:
            archive.writestr(name, b"{}")
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.asyncio
async def test_quick_check(s3_bucket):
    storage = s3_storage(s3_bucket)
    await put_bytes(s3_bucket, "o/a.wacz", b"12345")
    assert await quick_check(storage, "o/a.wacz", 5) is None
    assert await quick_check(storage, "o/a.wacz", 6) == "size_mismatch"
    assert await quick_check(storage, "o/b.wacz", 5) == "object_missing"


@pytest.mark.asyncio
async def test_deep_check(s3_bucket):
    storage = s3_storage(s3_bucket)
    good, broken = wacz(), wacz(["datapackage.json"])
    await put_bytes(s3_bucket, "o/good.wacz", good)
    await put_bytes(s3_bucket, "o/nopages.wacz", broken)
    await put_bytes(s3_bucket, "o/seeds.txt", b"https://example.com\n")
    limiter = RateLimiter(0)

    error, digest = await deep_check(
        storage, "o/good.wacz", len(good), sha(good), limiter=limiter
    )
    assert error is None and digest.sha256 == sha(good)
    assert (await deep_check(storage, "o/good.wacz", len(good), "sha256:" + sha(good)))[
        0
    ] is None
    assert (await deep_check(storage, "o/good.wacz", len(good), "0" * 64))[
        0
    ] == "sha256_mismatch"
    assert (await deep_check(storage, "o/good.wacz", len(good) + 1, sha(good)))[
        0
    ] == "size_mismatch"
    assert (await deep_check(storage, "o/good.wacz", len(good), "md5:x"))[
        0
    ] == "hash_unknown"
    assert (await deep_check(storage, "o/nopages.wacz", len(broken), sha(broken)))[
        0
    ] == "wacz_invalid:no_pages"
    assert (
        await deep_check(
            storage, "o/nopages.wacz", len(broken), sha(broken), check_wacz=False
        )
    )[0] is None
    # not a WACZ: no zip check
    text = b"https://example.com\n"
    assert (await deep_check(storage, "o/seeds.txt", len(text), sha(text)))[0] is None
    assert await deep_check(storage, "o/none.wacz", 1, sha(b"x")) == (
        "object_missing",
        None,
    )


@pytest.mark.asyncio
async def test_records_and_failed_list(mdb):
    checks = FileChecks(mdb)
    ref = FileRef("crawls", "c1", "files")
    await checks.record("a", "o/1.wacz", FileCheckKind.QUICK, ok=True, size=1, ref=ref)
    await checks.record(
        "a", "o/2.wacz", FileCheckKind.DEEP, ok=False, error="sha256_mismatch", ref=ref
    )
    await checks.record(
        "a", "o/3.wacz", FileCheckKind.QUICK, ok=False, error="object_missing", ref=ref
    )
    await checks.record(
        "b", "o/4.wacz", FileCheckKind.QUICK, ok=False, error="timeout", ref=ref
    )
    # newer result for the same file and kind replaces the old one
    await checks.record("a", "o/2.wacz", FileCheckKind.QUICK, ok=True, ref=ref)
    await checks.record(
        "a",
        "o/2.wacz",
        FileCheckKind.DEEP,
        ok=False,
        error="wacz_invalid:no_pages",
        ref=ref,
    )

    items, total = await checks.failed("a", page=1, page_size=1)
    assert total == 2
    assert [(i.filename, i.kind, i.error) for i in items] == [
        ("o/2.wacz", FileCheckKind.DEEP, "wacz_invalid:no_pages")
    ]
    items, _ = await checks.failed("a", page=2, page_size=1)
    assert [i.filename for i in items] == ["o/3.wacz"]
    assert await mdb[CHECKS_COLLECTION].count_documents({}) == 5

    assert await checks.forget("a", "o/2.wacz") == 2
    assert (await checks.failed("a"))[1] == 1


@pytest.mark.asyncio
async def test_prune_stale(mdb):
    checks = FileChecks(mdb)
    await mdb["crawls"].insert_one(
        {
            "_id": "c1",
            "files": [
                {
                    "filename": "o/kept.wacz",
                    "size": 1,
                    "hash": "h",
                    "storage": {"name": "a", "custom": False},
                }
            ],
        }
    )
    ref = FileRef("crawls", "c1", "files")
    await checks.record("a", "o/kept.wacz", FileCheckKind.QUICK, ok=False, ref=ref)
    await checks.record("a", "o/gone.wacz", FileCheckKind.QUICK, ok=False, ref=ref)
    # moved to bucket "a" from "z": the old failure in "z" no longer applies
    await checks.record("z", "o/kept.wacz", FileCheckKind.DEEP, ok=False, ref=ref)
    await mdb[REPLICAS_COLLECTION].insert_one(
        {"_id": "r/o/kept.wacz", "storageId": "r", "filename": "o/kept.wacz"}
    )
    await checks.record(
        "r", "o/kept.wacz", FileCheckKind.DEEP, ok=False, ref=ref, replica=True
    )
    await checks.record(
        "r", "o/gone.wacz", FileCheckKind.DEEP, ok=False, ref=ref, replica=True
    )

    assert await checks.prune_stale() == 3
    left = sorted(
        [(d["storageId"], d["filename"]) async for d in mdb[CHECKS_COLLECTION].find({})]
    )
    assert left == [("a", "o/kept.wacz"), ("r", "o/kept.wacz")]


@pytest.mark.asyncio
async def test_prune_keeps_replaced_failure_with_same_timestamp(mdb, monkeypatch):
    now = dt_now()
    checks = FileChecks(mdb, clock=lambda: now)
    ref = FileRef("crawls", "c1", "files")
    await checks.record("a", "o/1", FileCheckKind.DEEP, ok=False, error="old", ref=ref)

    async def concurrent_recheck(_doc):
        await checks.record(
            "a", "o/1", FileCheckKind.DEEP, ok=False, error="new", ref=ref
        )
        return False

    monkeypatch.setattr(checks, "_still_there", concurrent_recheck)
    assert await checks.prune_stale() == 0
    items, total = await checks.failed("a")
    assert total == 1 and items[0].error == "new"


@pytest.mark.asyncio
async def test_failed_sorted_newest_first(mdb):
    now = [dt_now()]
    checks = FileChecks(mdb, clock=lambda: now[0])
    for name in ("o/1", "o/2", "o/3"):
        await checks.record("a", name, FileCheckKind.QUICK, ok=False, error="x")
        now[0] += timedelta(seconds=1)
    items, _ = await checks.failed("a")
    assert [i.filename for i in items] == ["o/3", "o/2", "o/1"]
