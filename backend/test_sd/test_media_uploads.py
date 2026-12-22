"""Sending in parts, replacing and deleting books, against MongoDB and MinIO."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from btrixcloud.sd import media_uploads, storage_io
from btrixcloud.sd.media_api import init_media_api
from btrixcloud.sd.media_storage import MediaStorage, MediaStorageError
from btrixcloud.sd.media_uploads import MediaUploads
from btrixcloud.utils import dt_now
from test_sd.asgi import make_client
from test_sd.test_media_api import META, PUBLIC, SAMPLE, library, raw

__all__ = ["library"]
pytestmark = pytest.mark.asyncio
PART = 5 * storage_io.MIB
LONG = b"ID3" + bytes(range(256)) * 24000  # 6 MB, so two parts


@pytest.fixture(autouse=True)
def small_parts(monkeypatch):
    monkeypatch.setattr(media_uploads, "PART_BYTES", PART)
    monkeypatch.setattr(storage_io, "PART_BYTES", PART)


async def send(api, path, body, fmt, replaces=None):
    """Upload like the browser does. Returns the final status."""
    base = path.removesuffix("files") + "uploads"
    data = {"format": fmt, "size": len(body)}
    if replaces:
        data["replaces"] = replaces
    opened = await api.request("POST", base, data)
    if opened.status_code != 201:
        return opened.json()["detail"]
    upload = opened.json()
    url = f"{base}/{upload['id']}"
    for number in range(1, upload["parts"] + 1):
        start = (number - 1) * upload["partSize"]
        part = body[start : start + upload["partSize"]]
        result = await raw(api, f"{url}/parts/{number}", "PUT", part)
        if result.status != 204:
            return result.data
    assert (await api.request("POST", url + "/complete", {})).status_code == 202
    for _ in range(200):
        status = (await api.get(url)).json()
        if status["state"] != "finishing":
            return status
        await asyncio.sleep(0.05)
    raise AssertionError("not finished")


async def used(mdb, org):
    return (await mdb.organizations.find_one({"_id": org.id})).get("bytesStored", 0)


async def test_parts_become_one_private_file(library, mdb, sd_ops):
    api, path, org, _ = library
    status = await send(api, path, LONG, "mp3")
    assert status["state"] == "done" and not status["file"]["existing"]
    ident = status["file"]["id"]
    assert (await raw(api, f"{PUBLIC}/{ident}/content")).status == 404
    await api.request("PUT", f"{path}/{ident}", META)
    assert (await raw(api, f"{PUBLIC}/{ident}/content")).data == LONG
    info = (await api.get(f"{PUBLIC}/{ident}")).json()
    assert info["title"] == META["title"] and "public" not in info
    assert await used(mdb, org) == len(LONG)
    # The same file again costs nothing
    again = await send(api, path, LONG, "mp3")
    assert again["file"] == {"id": ident, "existing": True, "page": 1}
    assert await used(mdb, org) == len(LONG)
    assert await mdb.sd_media_files.count_documents({}) == 1


async def test_a_lost_part_can_be_sent_again(library):
    api, path, *_ = library
    base = path.removesuffix("files") + "uploads"
    upload = (
        await api.request("POST", base, {"format": "mp3", "size": len(LONG)})
    ).json()
    url = f"{base}/{upload['id']}"
    assert (await raw(api, url + "/parts/1", "PUT", LONG[: PART - 1])).status == 400
    assert (await raw(api, url + "/parts/3", "PUT", b"x")).status == 400
    assert (await raw(api, url + "/parts/1", "PUT", b"<" * PART)).status == 400
    assert (await raw(api, url + "/parts/2", "PUT", LONG[PART:])).status == 204
    assert (await api.request("POST", url + "/complete", {})).status_code == 400
    for _ in range(2):
        assert (await raw(api, url + "/parts/1", "PUT", LONG[:PART])).status == 204
    assert (await api.get(url)).json()["received"] == [1, 2]
    assert (await api.request("DELETE", url)).status_code == 200
    assert (await api.get(url)).status_code == 404


async def test_replacing_keeps_the_link_and_details(library, mdb, sd_ops):
    api, path, org, _ = library
    ident = (await send(api, path, SAMPLE, "pdf"))["file"]["id"]
    await api.request("PUT", f"{path}/{ident}", META)
    old = await mdb.sd_media_files.find_one({})
    newer = SAMPLE + b"\nsecond edition"
    status = await send(api, path, newer, "pdf", ident)
    assert status["file"]["id"] == ident and not status["file"]["existing"]
    assert (await raw(api, f"{PUBLIC}/{ident}/content")).data == newer
    row = (await api.get(path)).json()["items"][0]
    assert row["publication"]["title"] == META["title"] and not row["managed"]
    assert await used(mdb, org) == len(newer)
    # Nothing changes when the new file is the old one
    assert (await send(api, path, newer, "pdf", ident))["file"]["existing"]
    assert await used(mdb, org) == len(newer)

    pending = await mdb.sd_pending_deletes.find_one({"filename": old["filename"]})
    assert pending["reason"] == "media_replaced"
    later = dt_now() + timedelta(hours=2)
    sd_ops.pending_deletes.clock = lambda: later
    await sd_ops.pending_deletes.process_due(sd_ops.registry)
    storage = sd_ops.registry.get_s3_storage(old["storage"]["name"])
    assert await storage_io.head_size(storage, old["filename"]) is None
    assert (await raw(api, f"{PUBLIC}/{ident}/content")).data == newer


async def test_replacement_that_fails_leaves_the_book(library, mdb, monkeypatch):
    api, path, org, _ = library
    ident = (await send(api, path, SAMPLE, "pdf"))["file"]["id"]
    other = (await send(api, path, SAMPLE + b"2", "pdf"))["file"]["id"]
    await api.request("PUT", f"{path}/{ident}", META)
    before = await used(mdb, org)
    twin = await send(api, path, SAMPLE + b"2", "pdf", ident)
    assert (twin["state"], twin["error"]) == ("failed", "duplicate_media")
    assert await send(api, path, b"ID3x", "mp3", ident) == "media_kind_mismatch"
    assert await send(api, path, SAMPLE, "pdf", str(uuid4())) == "media_not_found"
    with monkeypatch.context() as patch:
        wrong = AsyncMock(return_value=storage_io.ObjectDigest(1, "0" * 64))
        patch.setattr(storage_io, "hash_object", wrong)
        broken = await send(api, path, SAMPLE + b"3", "pdf", ident)
    assert (broken["state"], broken["error"]) == ("failed", "integrity_error")
    assert await used(mdb, org) == before
    assert (await raw(api, f"{PUBLIC}/{ident}/content")).data == SAMPLE
    assert other != ident and await mdb.sd_media_files.count_documents({}) == 2


async def test_deleting_frees_space(library, mdb, sd_ops):
    api, path, org, ops = library
    ident = (await send(api, path, SAMPLE, "pdf"))["file"]["id"]
    await api.request("PUT", f"{path}/{ident}", META)
    visitor = make_client(init_media_api, mdb, sd_ops, ops, superuser=False)
    assert (await visitor.request("DELETE", f"{path}/{ident}")).status_code == 403
    doc = await mdb.sd_media_files.find_one({})
    assert (await api.request("DELETE", f"{path}/{ident}")).status_code == 200
    assert (await api.request("DELETE", f"{path}/{ident}")).status_code == 404
    assert (await raw(api, f"{PUBLIC}/{ident}/content")).status == 404
    assert (await api.get(f"{PUBLIC}/{ident}")).status_code == 404
    assert await used(mdb, org) == 0
    pending = await mdb.sd_pending_deletes.find_one({"filename": doc["filename"]})
    assert pending["reason"] == "media_deleted"
    # The same file can come back
    assert not (await send(api, path, SAMPLE, "pdf"))["file"]["existing"]


async def test_imported_books_belong_to_their_app(library, mdb):
    api, path, *_ = library
    ident = (await send(api, path, SAMPLE, "pdf"))["file"]["id"]
    await mdb.sd_media_files.update_one({}, {"$set": {"sync": {"status": "active"}}})
    row = (await api.get(path)).json()["items"][0]
    assert row["managed"] and "sync" not in row
    assert (await api.request("DELETE", f"{path}/{ident}")).status_code == 409
    assert await send(api, path, SAMPLE + b"2", "pdf", ident) == "media_managed"
    await mdb.sd_media_files.update_one({}, {"$set": {"sync.status": "superseded"}})
    assert (await api.request("DELETE", f"{path}/{ident}")).status_code == 200


async def test_a_moved_file_is_not_lost(library, mdb, sd_ops):
    """A migration can change the bucket between reading and changing a record."""
    api, path, org, _ = library
    ident = UUID((await send(api, path, SAMPLE, "pdf"))["file"]["id"])
    store = MediaStorage(mdb, sd_ops)
    current = await store.find(org.id, ident)
    stale = {**current, "storage": {**current["storage"], "name": "elsewhere"}}
    store.find = AsyncMock(side_effect=[stale, current])
    assert (await store.remove(org.id, ident))["storage"] == current["storage"]
    store.find = AsyncMock(return_value=stale)
    with pytest.raises(MediaStorageError):
        await store.remove(org.id, ident)


async def test_interrupted_uploads_are_settled(library, mdb, sd_ops):
    api, path, org, _ = library
    uploads = MediaUploads(mdb, MediaStorage(mdb, sd_ops))
    abandoned = await uploads.create(org, "ebook", "pdf", len(SAMPLE))
    cut_off = await uploads.create(org, "ebook", "pdf", len(SAMPLE))
    assert await uploads.store.reserve(org.id, len(SAMPLE))
    await mdb.sd_media_uploads.update_one(
        {"_id": cut_off["_id"]}, {"$set": {"state": "finishing", "charged": True}}
    )
    saved = await uploads.create(org, "ebook", "pdf", len(SAMPLE))
    await mdb.sd_media_uploads.update_one(
        {"_id": saved["_id"]}, {"$set": {"state": "finishing"}}
    )
    await mdb.sd_media_files.insert_one(
        {"_id": saved["_id"], "oid": org.id, "filename": saved["filename"]}
    )
    await uploads.cleanup()
    assert await mdb.sd_media_uploads.count_documents({"state": "finishing"}) == 2
    now = dt_now()
    uploads.clock = lambda: now + timedelta(minutes=6)
    base = path.removesuffix("files") + "uploads"
    await uploads.cleanup()
    status = (await api.get(f"{base}/{cut_off['_id']}")).json()
    assert (status["state"], status["error"]) == ("failed", "upload_interrupted")
    assert (await api.get(f"{base}/{saved['_id']}")).json()["state"] == "done"
    assert await used(mdb, org) == 0
    uploads.clock = lambda: now + timedelta(hours=25)
    await uploads.cleanup()
    assert not await mdb.sd_media_uploads.find_one({"_id": abandoned["_id"]})


async def test_quota_covers_the_whole_file(library, mdb):
    api, path, org, _ = library
    await mdb.organizations.update_one(
        {"_id": org.id}, {"$set": {"quotas.storageQuota": 5}}
    )
    status = await send(api, path, SAMPLE, "pdf")
    assert (status["state"], status["error"]) == ("failed", "storage_quota_reached")
    assert await used(mdb, org) == 0
