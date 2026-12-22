"""Run the HTTP contract against disposable MongoDB and MinIO fixtures."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic import ValidationError

from btrixcloud.orgs import OrgOps
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.media_api import LibraryLinks, byte_range, init_media_api
from btrixcloud.sd.media_storage import (
    MediaIngestCancelled,
    MediaStorage,
    MediaStorageError,
)
from test_sd.asgi import make_client

PUBLIC = "/api/sd/public/media"
SAMPLE = b"%PDF-1.7\narchive\n%%EOF"
META = {
    "title": "星梦·书库",
    "authors": ["Lee", "张三"],
    "description": "sample",
    "public": True,
}


async def raw(api, url, method="GET", body=b"", **headers):
    parts = urlsplit(url)
    sent = False
    messages = []

    async def receive():
        nonlocal sent
        if sent:
            await asyncio.Event().wait()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    headers["content-length"] = str(len(body))
    await api.app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "method": method,
            "scheme": "http",
            "path": parts.path,
            "query_string": parts.query.encode(),
            "client": ("127.0.0.1", 8888),
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        },
        receive,
        send,
    )
    return SimpleNamespace(
        status=messages[0]["status"],
        headers=dict(messages[0]["headers"]),
        data=b"".join(m.get("body", b"") for m in messages),
    )


@pytest_asyncio.fixture
async def library(mdb, sd_ops, sd_org):
    await create_sd_indexes(mdb)
    await sd_ops.registry.refresh()
    sd_org.readOnly = False
    ops = OrgOps.__new__(OrgOps)
    ops.orgs = mdb.organizations
    ops.get_org_by_id = AsyncMock(return_value=sd_org)
    api = make_client(init_media_api, mdb, sd_ops, ops)
    return api, f"/api/sd/media/{sd_org.id}/files", sd_org, ops


@pytest.mark.parametrize(
    "link",
    [
        "//other.test",
        "javascript:example",
        "https://user@other.test",
        "/\\other.test",
        "https://other.test/?api=key",
        "http://other.test",
        "/\n",
    ],
)
def test_library_links_reject_ambiguous_destinations(link):
    with pytest.raises(ValidationError):
        LibraryLinks(ebook=link)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, (0, 15)),
        ("bytes=2-", (2, 15)),
        ("bytes=-4", (12, 15)),
        ("bytes=2-30", (2, 15)),
    ],
)
def test_ranges(header, expected):
    assert byte_range(header, 16) == expected


@pytest.mark.asyncio
async def test_library_publish_read_withdraw(library, mdb):
    api, path, org, _ = library
    svc = await api.request(
        "PUT",
        "/api/sd/media/services",
        {"ebook": "https://books.example.test/", "audiobook": "/listen/"},
    )
    assert svc.status_code == 200
    result = await raw(api, path + "?format=pdf", "POST", SAMPLE)
    assert result.status == 201
    record = (await api.get(path)).json()["items"][0]
    ident = record["id"]
    content = f"{PUBLIC}/{ident}/content"
    assert (await raw(api, content)).status == 404
    assert (await api.get(PUBLIC + "?kind=ebook")).json()["total"] == 0
    assert (await api.request("PUT", path + "/" + ident, META)).status_code == 200
    for term in ("lee", "张三", "星梦"):
        result = (await api.get(PUBLIC + "?kind=ebook&q=" + quote(term))).json()
        assert result["total"] == 1 and result["items"][0]["title"] == META["title"]
        assert result["serviceUrl"] == "https://books.example.test/"
        assert set(result["items"][0]) == {
            "title",
            "authors",
            "description",
            "format",
            "id",
            "size",
            "orgName",
            "allowDownload",
        }
    assert (await api.get(PUBLIC + "?kind=ebook&q=.*")).json()["total"] == 0
    assert (await api.get(PUBLIC + "?kind=audiobook")).json()["total"] == 0
    assert (await raw(api, content + "?download=1")).status == 403
    head = await raw(api, content, "HEAD")
    assert head.status == 200 and not head.data
    assert head.headers[b"accept-ranges"] == b"bytes"
    assert int(head.headers[b"content-length"]) == len(SAMPLE)
    assert (await raw(api, content)).data == SAMPLE
    for request in [
        "bytes=-0",
        "bytes=0-2,4-7",
        "bytes=7-5",
        "bytes=50-",
        "bytes=²-",
        "bytes=" + "9" * 5000 + "-",
    ]:
        failed = await raw(api, content, range=request)
        assert (
            failed.status == 416
            and failed.headers[b"content-range"] == f"bytes */{len(SAMPLE)}".encode()
        )
    await api.request("PUT", path + "/" + ident, {**META, "allowDownload": True})
    full = await raw(api, content + "?download=1")
    assert full.headers[b"content-disposition"].startswith(b"attachment;")
    assert full.data == SAMPLE
    await api.request("PUT", path + "/" + ident, {**META, "public": False})
    assert (await raw(api, content, range="bytes=1-3")).status == 404
    assert (await api.get(PUBLIC + "?kind=ebook")).json()["total"] == 0
    await api.request("PUT", path + "/" + ident, META)
    await mdb.organizations.delete_one({"_id": org.id})
    assert (await raw(api, content)).status == 404
    assert (await api.get(PUBLIC + "?kind=ebook")).json()["total"] == 0


@pytest.mark.asyncio
async def test_audio_seek_and_duplicate_upload(library, mdb):
    api, path, org, _ = library
    body = b"ID3" + bytes(range(256))
    url = path + "?format=mp3"
    results = await asyncio.gather(*(raw(api, url, "POST", body) for _ in range(2)))
    assert [r.status for r in results] == [201, 201]
    assert sum(b'"existing":true' in r.data for r in results) == 1
    items = (await api.get(path)).json()["items"]
    assert len(items) == 1
    assert (await mdb.organizations.find_one({"_id": org.id}))["bytesStored"] == len(
        body
    )
    key = items[0]["id"]
    await api.request("PUT", path + "/" + key, META)
    clip = await raw(api, f"{PUBLIC}/{key}/content", range="bytes=4-9")
    assert (clip.status, clip.data) == (206, body[4:10])
    assert clip.headers[b"content-range"] == b"bytes 4-9/259"
    assert clip.headers[b"content-type"] == b"audio/mpeg"
    await mdb.sd_media_files.update_many({}, {"$set": {"retiring": True}})
    assert (await raw(api, f"{PUBLIC}/{key}/content")).status == 404


@pytest.mark.asyncio
async def test_admin_guards_and_quota(library, mdb, sd_ops):
    api, path, org, ops = library
    visitor = make_client(init_media_api, mdb, sd_ops, ops, superuser=False)
    assert (await raw(visitor, path + "?format=pdf", "POST", SAMPLE)).status == 403
    assert (await visitor.get(path)).status_code == 403
    assert (
        await visitor.request("PUT", "/api/sd/media/services", {})
    ).status_code == 403
    assert (
        await api.request("PUT", path + "/" + str(uuid4()), META)
    ).status_code == 404
    assert (await raw(api, path + "?format=pdf", "POST", b"<html>")).status == 400
    await mdb.organizations.update_one(
        {"_id": org.id}, {"$set": {"quotas.storageQuota": 5}}
    )
    assert (await raw(api, path + "?format=pdf", "POST", SAMPLE)).status == 409
    assert await mdb.sd_media_files.count_documents({}) == 0


@pytest.mark.asyncio
async def test_failed_writes_release_quota(library, mdb, monkeypatch):
    api, path, org, _ = library
    fail = AsyncMock(
        side_effect=[MediaStorageError("storage_full"), MediaIngestCancelled()]
    )
    monkeypatch.setattr(MediaStorage, "ingest", fail)
    assert (await raw(api, path + "?format=pdf", "POST", SAMPLE)).status == 507
    with pytest.raises(asyncio.CancelledError):
        await raw(api, path + "?format=pdf", "POST", SAMPLE)
    assert (await mdb.organizations.find_one({"_id": org.id}))["bytesStored"] == 0


@pytest.mark.asyncio
async def test_epub_can_be_read_without_a_download(library):
    api, path, *_ = library
    book = b"PK\x03\x04" + bytes(26) + b"mimetypeapplication/epub+zip"
    assert (await raw(api, path + "?format=epub", "POST", book)).status == 201
    ident = (await api.get(path)).json()["items"][0]["id"]
    await api.request("PUT", f"{path}/{ident}", META)
    content = f"{PUBLIC}/{ident}/content"
    opened = await raw(api, content)
    assert opened.data == book
    assert opened.headers[b"content-disposition"].startswith(b"inline;")
    assert (await raw(api, content + "?download=1")).status == 403
