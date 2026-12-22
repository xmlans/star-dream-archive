from unittest.mock import AsyncMock
from uuid import uuid4

import pymongo
import pytest
import pytest_asyncio

from btrixcloud.sd.file_catalog import (
    CatalogCursor,
    FileRef,
    count_files,
    entries_of,
    find_entry,
    find_in_doc,
    iter_docs,
    ref_points_to,
    repoint,
)
from btrixcloud.sd.indexes import create_sd_indexes

OID_A, OID_B = uuid4(), uuid4()
PROFILE, UPLOAD, COLL = uuid4(), uuid4(), uuid4()


def f(name, storage, size=10, custom=False):
    return {
        "filename": name,
        "hash": "h-" + name,
        "size": size,
        "storage": {"name": storage, "custom": custom},
    }


def test_catalog_offline():
    doc = {
        "_id": "c",
        "files": [f("main", "a"), f("external", "a", custom=True)],
        "qaFinished": {"run": {"files": [f("qa", "b")]}, "bad.path": {}},
    }
    entries = entries_of("crawls", doc)
    assert [(e.ref.path, e.filename) for e in entries] == [
        ("files", "main"),
        ("qaFinished.run.files", "qa"),
    ]
    assert entries_of("crawls", doc, "b") == entries[1:]
    cursor = CatalogCursor(1, PROFILE)
    assert CatalogCursor.from_doc(cursor.to_doc()) == cursor


@pytest.mark.asyncio
async def test_cas_requires_original_version_offline():
    coll = AsyncMock()
    entry = entries_of("crawls", {"_id": "c", "files": [f("f1", "a")]})[0]
    await repoint({"crawls": coll}, entry, "a", "b")
    query = coll.update_one.await_args.args[0]
    match = query["files"]["$elemMatch"]
    assert match == {
        "filename": "f1",
        "size": 10,
        "hash": "h-f1",
        "storage.name": "a",
        "storage.custom": {"$ne": True},
    }


@pytest_asyncio.fixture
async def records(mdb):
    await mdb["crawls"].insert_many(
        [
            {
                "_id": "c1",
                "oid": OID_A,
                "files": [f("a/c1/1.wacz", "a"), f("a/c1/2.wacz", "a", 20)],
                "qa": {"files": [f("a/c1/qa.wacz", "b")]},
                "qaFinished": {"run1": {"files": [f("a/c1/qa1.wacz", "a")]}},
            },
            {"_id": "c2", "oid": OID_B, "files": [f("b/c2/1.wacz", "b")]},
            {"_id": "c3", "oid": OID_A, "files": [f("a/c3/1.wacz", "x", custom=True)]},
            {"_id": "c4", "oid": OID_A, "files": []},
        ]
    )
    await mdb["profiles"].insert_one(
        {"_id": PROFILE, "oid": OID_A, "resource": f("a/profiles/p.tar.gz", "a")}
    )
    await mdb["file_uploads"].insert_one(
        {"_id": UPLOAD, "oid": OID_A, **f("a/seeds/s.txt", "a")}
    )
    await mdb["collections"].insert_one(
        {
            "_id": COLL,
            "oid": OID_A,
            "thumbnail": f("a/thumb.png", "b"),
            "indexFile": f("a/index.cdxj", "a"),
        }
    )
    return mdb


async def names(mdb, **kwargs):
    out = []
    async for _, entries in iter_docs(mdb, **kwargs):
        out += [e.filename for e in entries]
    return out


@pytest.mark.asyncio
async def test_files_in_one_bucket(records):
    assert await names(records, storage_id="a") == [
        "a/c1/1.wacz",
        "a/c1/2.wacz",
        "a/c1/qa1.wacz",
        "a/profiles/p.tar.gz",
        "a/seeds/s.txt",
    ]
    assert await names(records, storage_id="b") == [
        "a/c1/qa.wacz",
        "b/c2/1.wacz",
        "a/thumb.png",
    ]
    # custom storages and the dedupe index are never listed
    everything = await names(records)
    assert "a/c3/1.wacz" not in everything and "a/index.cdxj" not in everything
    assert len(everything) == 8


@pytest.mark.asyncio
async def test_org_filter_and_count(records):
    assert await names(records, storage_id="b", oid=OID_B) == ["b/c2/1.wacz"]
    assert await count_files(records, storage_id="a") == (5, 60)


@pytest.mark.asyncio
async def test_entries_carry_their_ref(records):
    refs = {}
    async for _, entries in iter_docs(records, storage_id="a"):
        for entry in entries:
            refs[entry.filename] = entry
    assert refs["a/c1/qa1.wacz"].ref == FileRef("crawls", "c1", "qaFinished.run1.files")
    assert refs["a/profiles/p.tar.gz"].ref == FileRef("profiles", PROFILE, "resource")
    assert refs["a/seeds/s.txt"].ref == FileRef("file_uploads", UPLOAD, "")
    entry = refs["a/c1/2.wacz"]
    assert (entry.oid, entry.size, entry.hash, entry.storage_name) == (
        OID_A,
        20,
        "h-a/c1/2.wacz",
        "a",
    )
    assert FileRef.from_doc(entry.ref.to_doc()) == entry.ref


@pytest.mark.asyncio
async def test_resume_from_cursor(records):
    seen, saved = [], None
    async for cursor, entries in iter_docs(records, storage_id="a"):
        seen += [e.filename for e in entries]
        saved = cursor
        if len(seen) >= 3:  # stop after the first crawl
            break
    assert saved == CatalogCursor(0, "c1")
    restored = CatalogCursor.from_doc(saved.to_doc())
    rest = await names(records, storage_id="a", after=restored)
    assert rest == ["a/profiles/p.tar.gz", "a/seeds/s.txt"]
    assert CatalogCursor.from_doc(None) == CatalogCursor()


@pytest.mark.asyncio
async def test_repoint_is_conditional(records):
    entries = {}
    async for _, found in iter_docs(records, storage_id="a"):
        for entry in found:
            entries[entry.filename] = entry

    for name in (
        "a/c1/2.wacz",
        "a/c1/qa1.wacz",
        "a/profiles/p.tar.gz",
        "a/seeds/s.txt",
    ):
        entry = entries[name]
        assert await repoint(records, entry, "a", "n")
        assert await ref_points_to(records, entry.ref, name, "n")
        assert not await ref_points_to(records, entry.ref, name, "a")
        assert not await repoint(records, entry, "a", "n")  # already moved

    crawl = await records["crawls"].find_one({"_id": "c1"})
    assert [x["storage"]["name"] for x in crawl["files"]] == ["a", "n"]
    assert crawl["qa"]["files"][0]["storage"]["name"] == "b"


@pytest.mark.asyncio
async def test_repoint_rejects_replaced_object_and_missing_array(records):
    ref = FileRef("profiles", PROFILE, "resource")
    entry = await find_entry(records, ref, "a/profiles/p.tar.gz")
    await records["profiles"].update_one(
        {"_id": PROFILE}, {"$set": {"resource.hash": "replacement"}}
    )
    assert not await repoint(records, entry, "a", "n")

    qa = await find_entry(records, FileRef("crawls", "c1", "qa.files"), "a/c1/qa.wacz")
    await records["crawls"].update_one({"_id": "c1"}, {"$unset": {"qa": ""}})
    assert not await repoint(records, qa, "b", "n")


@pytest.mark.asyncio
async def test_find_entry_after_delete(records):
    ref = FileRef("crawls", "c2", "files")
    assert (await find_entry(records, ref, "b/c2/1.wacz")).size == 10
    await records["crawls"].update_one({"_id": "c2"}, {"$set": {"files": []}})
    assert await find_entry(records, ref, "b/c2/1.wacz") is None
    assert not await ref_points_to(records, ref, "b/c2/1.wacz")
    await records["crawls"].delete_one({"_id": "c2"})
    assert not await ref_points_to(records, ref, "b/c2/1.wacz")


@pytest.mark.asyncio
async def test_find_in_doc_follows_finished_qa(records):
    # a QA run ends: its files move from qa.files to qaFinished.<run>.files
    old_ref = FileRef("crawls", "c1", "qa.files")
    await records["crawls"].update_one(
        {"_id": "c1"},
        {
            "$set": {"qaFinished.run2": {"files": [f("a/c1/qa.wacz", "b")]}},
            "$unset": {"qa": ""},
        },
    )
    assert not await ref_points_to(records, old_ref, "a/c1/qa.wacz")
    found = await find_in_doc(records, old_ref, "a/c1/qa.wacz")
    assert found.ref == FileRef("crawls", "c1", "qaFinished.run2.files")
    assert await find_in_doc(records, old_ref, "a/c1/none.wacz") is None
    assert await find_in_doc(records, FileRef("crawls", "nope", "files"), "x") is None


@pytest.mark.asyncio
async def test_1b_indexes(mdb):
    await create_sd_indexes(mdb)
    await create_sd_indexes(mdb)  # idempotent
    ops = mdb["sd_storage_ops"]
    await ops.insert_one({"_id": 1, "activeKey": "migrate:a"})
    await ops.insert_one({"_id": 2})
    await ops.insert_one({"_id": 3})  # no key: not unique-checked
    with pytest.raises(pymongo.errors.DuplicateKeyError):
        await ops.insert_one({"_id": 4, "activeKey": "migrate:a"})
    replicas = mdb["sd_file_replicas"]
    await replicas.insert_one({"_id": "r/x", "filename": "x", "storageId": "r"})
    with pytest.raises(pymongo.errors.DuplicateKeyError):
        await replicas.insert_one({"_id": "other", "filename": "x", "storageId": "r"})
