"""Docker-mode dedupe index with real MongoDB and MinIO."""

import asyncio
import gzip
import hashlib
import json
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from zipfile import ZipFile

import pytest
import pytest_asyncio
from fastapi import HTTPException

from btrixcloud.basecrawls import BaseCrawlOps
from btrixcloud.models import DeleteCrawlList
from btrixcloud.sd import dedupe
from btrixcloud.sd.docker_crawl_manager import DockerCrawlManager
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.uploads import FilePreparer, UploadOps
from btrixcloud.utils import dt_now
from test_sd.conftest import put_bytes

# The agent API fixtures, on the same database.
from test_sd.test_sd_agent import ack, assigned, service  # noqa: F401

pytestmark = pytest.mark.asyncio

IMAGE, STYLE, TINY, OTHER = (
    hashlib.sha256(name.encode()).hexdigest() for name in ("image", "style", "t", "o")
)


def line(url, digest, size, mime="image/png", ts="20251221101010"):
    entry = {
        "url": url,
        "digest": f"sha-256:{digest}",
        "length": str(size),
        "offset": "0",
        "filename": "a.warc.gz",
        "mime": mime,
    }
    return f"test,a)/{url[-3:]} {ts} {json.dumps(entry)}\n".encode()


def wacz(*lines, compressed=True):
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("datapackage.json", "{}")
        archive.writestr("archive/a.warc.gz", b"not read")
        if compressed:
            archive.writestr("indexes/index.idx", "ignored")
            archive.writestr(
                "indexes/index.cdx.gz", b"".join(map(gzip.compress, lines))
            )
        else:
            archive.writestr("indexes/index.cdxj", b"".join(lines))
    return output.getvalue()


@pytest_asyncio.fixture
async def env(mdb, sd_ops, sd_org, s3_bucket, monkeypatch):
    monkeypatch.setattr(dedupe, "SETTLE", timedelta(0))
    await create_sd_indexes(mdb)
    await sd_ops.registry.refresh()
    coll_id = uuid4()
    await mdb.collections.insert_one(
        {"_id": coll_id, "oid": sd_org.id, "indexState": "importing"}
    )
    ctx = SimpleNamespace(
        mdb=mdb,
        storage_ops=sd_ops,
        org_ops=SimpleNamespace(get_org_by_id=AsyncMock(return_value=sd_org)),
    )
    s = SimpleNamespace(mdb=mdb, coll=coll_id, org=sd_org, ctx=ctx, count=0)

    async def add(crawl_id, *files, store=True, **fields):
        s.count += 1
        docs = []
        for number, data in enumerate(files):
            key = f"{sd_org.id}/{crawl_id}-{number}.wacz"
            if store:
                await put_bytes(s3_bucket, key, data)
            docs.append(
                {
                    "filename": key,
                    "size": len(data),
                    "hash": hashlib.sha256(data).hexdigest(),
                    "storage": {"name": "default"},
                }
            )
        doc = {
            "_id": crawl_id,
            "type": "crawl",
            "oid": sd_org.id,
            "state": "complete",
            "finished": dt_now() + timedelta(seconds=s.count),
            "collectionIds": [coll_id],
            "dedupeCollId": coll_id,
            "files": docs,
            **fields,
        }
        await mdb.crawls.insert_one(doc)
        return doc

    async def sync(**kwargs):
        await dedupe.enqueue(mdb, coll_id, **kwargs)
        await dedupe.run_dedupe_queue(ctx)
        return await mdb.collections.find_one({"_id": coll_id})

    async def running(crawl_id="new", **fields):
        return await add(crawl_id, state="running", finished=None, **fields)

    async def get(crawl_id):
        return await mdb.crawls.find_one({"_id": crawl_id})

    s.add, s.sync, s.running, s.get = add, sync, running, get
    return s


FIRST = wacz(
    line("https://a.test/i.png", IMAGE, 5000),
    line("https://a.test/again", IMAGE, 5000),
    line("https://a.test/tiny", TINY, 300),
    line("urn:pageinfo:https://a.test/", OTHER, 9000),
    b"broken line\n",
)
SECOND = wacz(
    line("https://b.test/i.png", IMAGE, 700, "warc/revisit"),
    line("https://b.test/s.css", STYLE, 2000),
    compressed=False,
)


async def test_import_finds_originals_and_counts_savings(env):
    s = env
    await s.add("c2", SECOND, wacz(line("https://b.test/o", OTHER, 1500)))
    await s.mdb.crawls.update_one(
        {"_id": "c2"}, {"$set": {"finished": dt_now() + timedelta(days=1)}}
    )
    await s.add("c1", FIRST)
    coll = await s.sync()
    assert coll["indexState"] == "ready"
    stats = coll["indexStats"]
    # c1 finished first, so the revisit of c2 is measured against it.
    assert (stats["totalCrawls"], stats["totalUrls"], stats["dupeUrls"]) == (2, 6, 1)
    assert stats["conservedSize"] == 5000 - 700
    assert stats["uniqueHashes"] == 3 and stats["updateProgress"] == 1
    assert stats["removedCrawls"] == 0
    assert (await s.get("c2"))["dedupeStats"]["conservedSize"] == 4300
    assert await s.mdb[dedupe.QUEUE].count_documents({}) == 0

    crawl = await s.running()
    found = await dedupe.lookup(s.mdb, crawl, [IMAGE, OTHER, TINY, "0" * 64])
    assert set(found) == {IMAGE, OTHER}
    assert found[IMAGE]["crawlId"] == "c1" and found[IMAGE]["index"] == 0
    assert found[IMAGE]["url"] == "https://a.test/i.png"
    assert found[OTHER]["index"] == 1 and found[OTHER]["filename"] == "c2-1.wacz"

    # Repeating a run changes nothing.
    assert (await s.sync())["indexStats"] == stats
    assert (await s.sync(rebuild=True))["indexStats"] == stats
    assert await s.mdb[dedupe.QUEUE].count_documents({}) == 0


async def test_lookup_links_archives_and_skips_unusable_ones(env):
    s = env
    await s.add("c1", FIRST, requiredByCrawls=None)
    await s.add("c2", FIRST)
    await s.sync()
    crawl = await s.running(requiresCrawls=None)
    assert (await dedupe.lookup(s.mdb, crawl, [IMAGE]))[IMAGE]["crawlId"] == "c1"
    assert (await s.get("c1"))["requiredByCrawls"] == ["new"]
    assert (await s.get("new"))["requiresCrawls"] == ["c1"]
    assert not (await s.get("c2")).get("requiredByCrawls")

    # Falls back to another copy at once, before the index is updated.
    await s.mdb.crawls.update_one({"_id": "c1"}, {"$set": {"deleting": dt_now()}})
    assert (await dedupe.lookup(s.mdb, crawl, [IMAGE]))[IMAGE]["crawlId"] == "c2"
    await s.mdb.crawls.update_one({"_id": "c2"}, {"$set": {"collectionIds": []}})
    assert await dedupe.lookup(s.mdb, crawl, [IMAGE]) == {}

    coll = await s.sync()
    assert coll["indexStats"]["totalCrawls"] == 0
    assert await s.mdb[dedupe.ENTRIES].count_documents({}) == 0


async def test_disabled_index_answers_nothing_and_is_removed(env):
    s = env
    await s.add("c1", FIRST)
    await s.sync()
    await s.mdb.collections.update_one({"_id": s.coll}, {"$set": {"indexState": None}})
    crawl = await s.running()
    assert await dedupe.lookup(s.mdb, crawl, [IMAGE]) == {}
    manager = DockerCrawlManager(s.mdb)
    await manager.delete_dedupe_index_resources(str(s.org.id), str(s.coll))
    await dedupe.run_dedupe_queue(s.ctx)
    for name in (dedupe.ENTRIES, dedupe.CRAWLS, dedupe.QUEUE):
        assert await s.mdb[name].count_documents({}) == 0
    assert not (await s.mdb.collections.find_one({"_id": s.coll}))["indexState"]


async def test_one_bad_archive_does_not_stop_the_others(env):
    s = env
    await s.add("damaged", b"this is not a zip file" * 10)
    await s.add("absent", FIRST, store=False)
    await s.add("good", SECOND)
    coll = await s.sync()
    assert coll["indexState"] == "ready" and coll["indexStats"]["totalCrawls"] == 2
    damaged = await s.mdb[dedupe.CRAWLS].find_one({"crawlId": "damaged"})
    assert damaged["problems"]
    # The missing object may come back, the broken one will not.
    job = await s.mdb[dedupe.QUEUE].find_one({})
    assert job["queued"] > dt_now()


async def test_change_during_a_run_stays_queued(env, monkeypatch):
    s = env
    await s.add("c1", FIRST)
    original = dedupe._import

    async def slow(*args):
        await original(*args)
        await dedupe.enqueue(s.mdb, s.coll)

    monkeypatch.setattr(dedupe, "_import", slow)
    await s.sync()
    assert await s.mdb[dedupe.QUEUE].count_documents({}) == 1


def base_ops(s):
    ops = BaseCrawlOps.__new__(BaseCrawlOps)
    ops.mdb, ops.crawls = s.mdb, s.mdb.crawls
    ops.page_ops = ops.crawl_log_ops = ops.colls = AsyncMock()
    ops.event_webhook_ops = ops.background_job_ops = AsyncMock()
    ops.storage_ops = SimpleNamespace(delete_file_object=AsyncMock(return_value=True))
    ops.orgs = AsyncMock(storage_quota_reached=lambda org: False)
    ops.delete_all_crawl_qa_files = AsyncMock(return_value=[])
    ops.assert_crawl_deletion_permissions = AsyncMock()
    return ops


async def delete(s, *ids):
    count, _, failures, _ = await base_ops(s).delete_crawls(
        s.org, DeleteCrawlList(crawl_ids=list(ids)), "crawl"
    )
    return count, failures


@pytest_asyncio.fixture
async def linked(env):
    """c1 holds the content that new refers to."""
    s = env
    for key in ("c1", "new"):
        await s.add(key, FIRST, userid=uuid4(), started=dt_now(), cid=uuid4())
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$set": {"requiredByCrawls": ["new"]}}
    )
    await s.mdb.crawls.update_one({"_id": "new"}, {"$set": {"requiresCrawls": ["c1"]}})
    return s


async def test_needed_archive_cannot_be_deleted_alone(linked):
    s = linked
    with pytest.raises(HTTPException) as exc:
        await delete(s, "c1")
    assert (exc.value.status_code, exc.value.detail) == (400, dedupe.BLOCKED)
    assert not (await s.get("c1")).get("deleting")
    # Deleting the dependent archive frees the other one.
    assert await delete(s, "new") == (1, [])
    assert (await s.get("c1"))["requiredByCrawls"] == []
    assert await delete(s, "c1") == (1, [])


async def test_both_together_dependents_first(linked):
    assert await delete(linked, "c1", "new") == (2, [])


async def test_chain_across_indexes_is_deleted_from_the_end(linked):
    s = linked
    await s.add("c0", FIRST, userid=uuid4(), started=dt_now(), cid=uuid4())
    await s.mdb.crawls.update_one({"_id": "c0"}, {"$set": {"requiredByCrawls": ["c1"]}})
    await s.mdb.crawls.update_one({"_id": "c1"}, {"$set": {"requiresCrawls": ["c0"]}})
    order = await dedupe.deletion_order(s.mdb, ["c0", "c1", "new"])
    assert order == ["new", "c1", "c0"]
    assert await delete(s, "c0", "c1", "new") == (3, [])


async def test_original_stays_if_the_dependent_cannot_be_deleted(linked, monkeypatch):
    s = linked
    original = BaseCrawlOps._delete_crawl_files

    async def failing(self, crawl, *args):
        if crawl.id == "new":
            return 0, ["new.wacz"]
        return await original(self, crawl, *args)

    monkeypatch.setattr(BaseCrawlOps, "_delete_crawl_files", failing)
    count, failures = await delete(s, "c1", "new")
    assert count == 0 and sorted(failures) == ["c1", "new"]


async def test_leftover_ids_do_not_block_and_a_new_claim_does(linked):
    s = linked
    await s.mdb.crawls.update_one({"_id": "new"}, {"$set": {"state": "failed"}})
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$push": {"requiredByCrawls": "long-gone"}}
    )
    condition = await dedupe.not_needed(s.mdb, "c1")
    ops = base_ops(s)
    # Claimed between the check and the write that starts the deletion.
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$push": {"requiredByCrawls": "late"}}
    )
    assert not await ops.acquire_crawl_for_deletion("c1", s.org, "crawl", condition)
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$pull": {"requiredByCrawls": "late"}}
    )
    assert await ops.acquire_crawl_for_deletion("c1", s.org, "crawl", condition)


async def test_kubernetes_mode_deletes_as_upstream_does(linked, monkeypatch):
    monkeypatch.setenv("DEPLOY_MODE", "k8s")
    assert await delete(linked, "c1") == (1, [])


async def test_claim_and_deletion_never_both_succeed(env):
    s = env
    for number in range(12):
        await s.add(
            f"c{number:02}", wacz(line("https://a.test/x", f"{number:064}", 4000))
        )
    await s.sync()
    crawl = await s.running()

    async def attempt(number):
        crawl_id = f"c{number:02}"
        condition = await dedupe.not_needed(s.mdb, crawl_id)
        await asyncio.sleep(0)
        started = condition is not None and await base_ops(
            s
        ).acquire_crawl_for_deletion(crawl_id, s.org, "crawl", condition)
        return bool(started)

    for number in range(12):
        await s.mdb.crawls.update_one(
            {"_id": f"c{number:02}"},
            {"$set": {"userid": uuid4(), "started": dt_now(), "cid": uuid4()}},
        )
        deleted, found = await asyncio.gather(
            attempt(number), dedupe.lookup(s.mdb, crawl, [f"{number:064}"])
        )
        assert deleted != bool(found)


async def test_finish_commits_or_releases(linked):
    s = linked
    crawl = await s.get("new")
    await dedupe.finish_crawl(s.mdb, crawl, success=True)
    assert await s.mdb[dedupe.QUEUE].find_one({"collId": s.coll})
    for _ in range(2):
        await dedupe.finish_crawl(s.mdb, crawl, success=False)
        assert (await s.get("new"))["requiresCrawls"] == []
        assert (await s.get("c1"))["requiredByCrawls"] == []


async def test_node_may_only_ask_for_its_running_crawl(assigned):  # noqa: F811
    s = assigned
    coll_id = uuid4()
    await s.mdb.collections.insert_one(
        {"_id": coll_id, "oid": s.task.oid, "indexState": "ready"}
    )
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$set": {"oid": s.task.oid, "dedupeCollId": coll_id}}
    )
    files = [{"filename": "x/old.wacz", "size": 9, "hash": "ab"}]
    await s.mdb.crawls.insert_one(
        {
            "_id": "old",
            "oid": s.task.oid,
            "state": "complete",
            "files": files,
            "collectionIds": [coll_id],
        }
    )
    await s.mdb[dedupe.CRAWLS].insert_one(
        {"_id": f"{coll_id}:old", "collId": coll_id, "files": ["x/old.wacz"]}
    )
    row = {"c": coll_id, "h": IMAGE, "k": "old", "f": 0, "u": "https://a.test/"}
    await s.mdb[dedupe.ENTRIES].insert_one({**row, "t": "20251221101010", "s": 5000})
    await ack(s)

    path, body = (
        s.path + "/dedupe",
        {"leaseId": s.payload["leaseId"], "hashes": [IMAGE]},
    )
    response = await s.post(path, body, s.token)
    assert response.json()["found"][IMAGE] == {
        "crawlId": "old",
        "index": 0,
        "url": "https://a.test/",
        "ts": "20251221101010",
        "size": 5000,
        "filename": "old.wacz",
        "fileSize": 9,
        "fileHash": "ab",
    }
    # No sequence is used up, so progress reports are not disturbed.
    assert (await s.queue.get_task(s.task.id)).lastSeq == 1
    assert (await s.post(path, body)).status_code == 401
    other = {**body, "leaseId": str(uuid4())}
    assert (await s.post(path, other, s.token)).status_code == 409
    for hashes in ([], ["$ne"], [IMAGE] * 201):
        reply = await s.post(path, {**body, "hashes": hashes}, s.token)
        assert reply.status_code == 422
    s.now += timedelta(hours=1)
    assert (await s.post(path, body, s.token)).status_code == 409


def test_rows_that_the_crawler_could_not_read_are_skipped():
    good = line("https://a.test/x", IMAGE, 10)
    assert dedupe.parse_row(good).hash == IMAGE
    for bad in (
        line("https://a.test/a b", IMAGE, 10),
        line("ftp://a.test/", IMAGE, 10),
        line("https://a.test/x", IMAGE, 0),
        line("https://a.test/x", "short", 10),
        line("https://a.test/x", IMAGE, 10, ts="2025"),
        b"test {}\n",
        b"\xff\xfe \xff {}\n",
    ):
        assert dedupe.parse_row(bad) is None


async def test_claim_between_the_two_reads_of_a_deletion_is_seen(env, monkeypatch):
    s = env
    await s.add("c1", FIRST, requiredByCrawls=["long-gone"])
    await s.sync()
    await s.mdb.crawls.update_one(
        {"_id": "c1"}, {"$set": {"requiredByCrawls": ["long-gone"]}}
    )
    crawl = await s.running()
    original = dedupe.blockers

    async def claimed_right_after(mdb, crawl_ids):
        result = await original(mdb, crawl_ids)
        assert await dedupe.lookup(mdb, crawl, [IMAGE])
        return result

    monkeypatch.setattr(dedupe, "blockers", claimed_right_after)
    condition = await dedupe.not_needed(s.mdb, "c1")
    result = await s.mdb.crawls.update_one(
        {"_id": "c1", **condition}, {"$set": {"deleting": dt_now()}}
    )
    assert result.matched_count == 0


async def test_rows_only_count_for_the_files_they_were_read_from(env):
    s = env
    await s.add("c1", FIRST)
    await s.sync()
    crawl = await s.running()
    for change in (
        {"state": "processing-upload"},
        {"state": "complete", "files.0.filename": "another.wacz"},
    ):
        await s.mdb.crawls.update_one({"_id": "c1"}, {"$set": change})
        assert await dedupe.lookup(s.mdb, crawl, [IMAGE]) == {}
    assert not (await s.get("c1")).get("requiredByCrawls")


async def test_half_deleted_archive_is_not_offered_again(env, monkeypatch):
    s = env
    await s.add("c1", FIRST, userid=uuid4(), started=dt_now(), cid=uuid4())
    await s.sync()

    async def failing(self, crawl, *args):
        return 0, ["c1.wacz"]

    monkeypatch.setattr(BaseCrawlOps, "_delete_crawl_files", failing)
    assert await delete(s, "c1") == (0, ["c1"])
    assert not (await s.get("c1")).get("deleting")
    await s.sync()
    assert await dedupe.lookup(s.mdb, await s.running(), [IMAGE]) == {}


async def test_leftover_claims_are_cleaned_up(env):
    s = env
    names = ["done", "canceled", "unlinked", "busy", "gone"]
    await s.add("c1", FIRST, requiredByCrawls=names)
    await s.add("done", SECOND, requiresCrawls=["c1"])
    await s.add("unlinked", SECOND)
    await s.running("busy")
    await s.add("canceled", state="canceled", requiresCrawls=["c1"])
    await s.sync()
    assert (await s.get("c1"))["requiredByCrawls"] == ["done", "busy"]

    await dedupe.abandon(s.mdb, "done")
    assert (await s.get("c1"))["requiredByCrawls"] == ["busy"]
    assert (await s.get("done"))["requiresCrawls"] == []


async def test_stopped_import_is_repeated_or_removed(env, monkeypatch):
    s = env
    await s.add("c1", FIRST)

    async def broken(*args):
        raise RuntimeError("stopped")

    monkeypatch.setattr(dedupe, "_saved", broken)
    stats = (await s.sync())["indexStats"]
    assert stats["totalCrawls"] == 0
    assert await s.mdb[dedupe.ENTRIES].count_documents({}) > 0
    assert await dedupe.lookup(s.mdb, await s.running(), [IMAGE]) == {}
    await s.mdb.crawls.delete_one({"_id": "c1"})
    await s.sync()
    assert await s.mdb[dedupe.ENTRIES].count_documents({}) == 0


async def test_mixed_selection_is_refused_as_a_whole(linked):
    s = linked
    await s.mdb.crawls.update_one({"_id": "c1"}, {"$set": {"type": "upload"}})
    await s.add("free", FIRST, userid=uuid4(), started=dt_now(), cid=uuid4())
    ops = base_ops(s)

    async def get_base_crawl(crawl_id, org):
        return SimpleNamespace(type=(await s.get(crawl_id))["type"])

    ops.get_base_crawl = get_base_crawl
    ops.crawl_configs = AsyncMock()
    wanted = DeleteCrawlList(crawl_ids=["free", "c1"])
    with pytest.raises(HTTPException):
        await ops.delete_crawls_all_types(wanted, s.org)
    assert await s.get("free")
    # Deleting an organization removes everything.
    result = await ops.delete_crawls_all_types(wanted, s.org, delete_needed=True)
    assert not result.failures and not await s.get("c1")


async def test_needed_upload_cannot_be_replaced(linked):
    s = linked
    await s.mdb.crawls.update_one({"_id": "c1"}, {"$set": {"type": "upload"}})
    ops = base_ops(s)
    ops.__class__ = UploadOps
    ops.get_upload = AsyncMock(return_value=SimpleNamespace(id="c1", state="complete"))
    ops.orgs.can_write_data = lambda *args, **kwargs: None

    async def replace():
        args = (None, "new.wacz", None, None, None, None, s.org, None, "c1")
        await ops.upload_stream(*args)

    with pytest.raises(HTTPException) as exc:
        await replace()
    assert exc.value.detail == dedupe.BLOCKED

    # Claimed while the new file was uploading: that file is removed again.
    await s.mdb.crawls.update_one({"_id": "new"}, {"$set": {"state": "failed"}})

    async def claim(*args, **kwargs):
        await s.mdb.crawls.update_one({"_id": "new"}, {"$set": {"state": "running"}})
        return True

    ref = SimpleNamespace(get_storage_extra_path=lambda oid: f"{oid}/")
    ops.storage_ops.select_storage_ref = AsyncMock(return_value=ref)
    ops.storage_ops.do_upload_multipart = claim
    file = SimpleNamespace(filename="new-file")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(FilePreparer, "get_crawl_file", lambda self, storage: file)
        with pytest.raises(HTTPException) as exc:
            await replace()
    assert exc.value.detail == dedupe.BLOCKED
    ops.storage_ops.delete_file_object.assert_awaited_once_with(s.org, file)
    assert not (await s.get("c1")).get("deleting")
