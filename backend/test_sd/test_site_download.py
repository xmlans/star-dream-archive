"""Exercise the real public route, WACZ writer and stream with local stubs."""

import asyncio
import gzip
import hashlib
import io
import json
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZipFile

import pytest
from fastapi import FastAPI

from btrixcloud.colls import init_collections_api
from btrixcloud.sd import site_download as sd
from btrixcloud.sd.portal import LIVE

pytestmark = pytest.mark.asyncio


def sample(path):
    url = "https://demo.test/" + path
    body = gzip.compress(
        (
            f"WARC/1.1\r\nWARC-Target-URI: {url}\r\nWARC-Type: response\r\n"
            "Content-Length: 2\r\n\r\nok\r\n\r\n"
        ).encode()
    )
    stream = io.BytesIO()
    entry = {"filename": "x.warc.gz", "offset": 0, "length": len(body), "url": url}
    with ZipFile(stream, "w") as z:
        z.writestr("archive/x.warc.gz", body)
        z.writestr(
            "indexes/index.cdxj",
            f"test,demo)/{path} 20250101000000 " + json.dumps(entry),
        )
        z.writestr("pages/pages.jsonl", json.dumps({"url": url}))
    return stream.getvalue()


@pytest.fixture
def site(monkeypatch):
    org = SimpleNamespace(id=uuid4(), slug="org")
    coll = dict(_id=uuid4(), oid=org.id, slug="books", name="书库", access="public")
    data = {path: sample(path) for path in ["a", "b"]}
    files = [
        dict(
            filename=key,
            hash=hashlib.sha256(value).hexdigest(),
            size=len(value),
            storage={"name": "primary"},
        )
        for key, value in data.items()
    ]
    opened = []
    state = SimpleNamespace(coll=coll, files=files, data=data, opened=opened, hook=None)
    mdb = {
        name: MagicMock()
        for name in ["collections", "crawls", "pages", "crawl_configs"]
    }

    async def lookup(query):
        assert query["oid"] == org.id and query["access"] == {
            "$in": ["public", "unlisted"]
        }
        assert query.get("_id", coll["_id"]) == coll["_id"]
        if coll["access"] in query["access"]["$in"]:
            return coll.copy()
        return None

    mdb["collections"].find_one = lookup

    def find(match, fields):
        assert match == {
            **LIVE,
            "oid": org.id,
            "collectionIds": coll["_id"],
            "files.0": {"$exists": True},
        }
        cursor = MagicMock()
        cursor.sort.return_value.limit.return_value.__aiter__.return_value = [
            {"_id": f"crawl_{n}", "files": [file]} for n, file in enumerate(files)
        ]
        return cursor

    mdb["crawls"].find = find

    async def get_object(Bucket, Key):
        assert Bucket == "test"
        key = Key.removeprefix("prefix/")
        opened.append(key)
        value = data[key]

        async def chunks(chunk_size):
            if state.hook:
                await state.hook()
            yield value[:10]
            yield value[10:]

        body = MagicMock(iter_chunks=chunks)
        return {"ContentLength": len(value), "Body": body}

    @asynccontextmanager
    async def s3(storage):
        assert storage == "replica"
        yield SimpleNamespace(get_object=get_object), "test", "prefix/"

    monkeypatch.setattr(sd.storage_io, "s3_client", s3)
    storage = SimpleNamespace(
        sign_storage_refs=AsyncMock(return_value={"a": "replica", "b": "replica"}),
        get_org_storage_by_ref=lambda org, ref: ref,
    )
    orgs = SimpleNamespace(
        get_org_by_slug=AsyncMock(return_value=org),
        org_owner_dep=lambda: None,
        org_crawl_dep=lambda: None,
        org_viewer_dep=lambda: None,
        org_public=lambda: None,
    )
    app = FastAPI()
    state.ops = init_collections_api(
        app, mdb, orgs, storage, None, None, None, lambda: None
    )
    state.app = app
    return state


async def request(site, host="DEMO.test", *, whole=False, disconnect=False):
    messages = []
    path = "/public/orgs/org/collections/books/download" + ("" if whole else "-site")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "scheme": "http",
        "headers": [],
        "path": path,
        "query_string": f"host={quote(host)}".encode(),
    }

    async def send(message):
        messages.append(message)
        if disconnect and message["type"] == "http.response.body":
            raise OSError("disconnected")

    await site.app(scope, AsyncMock(), send)
    return SimpleNamespace(
        status=messages[0]["status"],
        headers=dict(messages[0]["headers"]),
        body=b"".join(m.get("body", b"") for m in messages),
    )


@pytest.mark.parametrize("access", ["public", "unlisted"])
async def test_single_site_multiple_crawls(site, access):
    site.coll["access"] = access
    response = await request(site)
    assert response.status == 200
    assert response.headers[b"content-type"] == b"application/wacz+zip"
    assert b"demo.test.wacz" in response.headers[b"content-disposition"]
    assert int(response.headers[b"content-length"]) == len(response.body)
    with ZipFile(io.BytesIO(response.body)) as result:
        pages = result.read("pages/pages.jsonl").splitlines()
        assert [json.loads(p)["url"] for p in pages[1:]] == [
            "https://demo.test/a",
            "https://demo.test/b",
        ]
    assert site.opened == ["a", "b"]
    assert (await request(site, "other.test")).status == 404


@pytest.mark.parametrize("whole", [True, False])
async def test_shared_download_policy(site, whole):
    site.coll["allowPublicDownload"] = False
    assert (await request(site, whole=whole)).status == 403
    site.coll.update(access="private", allowPublicDownload=True)
    assert (await request(site, whole=whole)).status == 404
    assert not site.opened


async def test_unicode_name_and_host(site):
    site.ops.get_collection_out = AsyncMock(
        return_value=SimpleNamespace(name="书库", description="", resources=[])
    )
    site.ops.storage_ops.download_streaming_wacz = AsyncMock(return_value=iter([b"ok"]))
    whole = await request(site, whole=True)
    assert whole.status == 200 and whole.body == b"ok"
    assert whole.headers[b"content-disposition"].decode("ascii") == sd.wacz_disposition(
        "书库"
    )
    header = sd.wacz_disposition('书库/档案"\r\n')
    assert (
        header.isascii()
        and "filename*=UTF-8''" + quote("书库_档案___") + ".wacz" in header
    )
    assert sd._hostname("[2001:db8::1]") == "2001:db8::1"
    for invalid in [
        "https://site.test",
        "demo.test:80",
        "login@example.test",
        "*.test",
        "..",
    ]:
        assert (await request(site, invalid)).status == 400
    assert not site.opened


@pytest.mark.parametrize(
    "change,code", [("private", 404), ("disabled", 403), ("removed", 409)]
)
async def test_access_change_while_staging(site, change, code):
    async def mutate():
        site.hook = None
        if change == "removed":
            site.files.pop()
        elif change == "private":
            site.coll["access"] = "private"
        else:
            site.coll["allowPublicDownload"] = False

    site.hook = mutate
    assert (await request(site)).status == code


async def test_size_limit_integrity_and_invalid_archive(site, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(sd, "MAX_INPUT", 1)
        assert (await request(site)).status == 413
    with monkeypatch.context() as patch:
        patch.setattr(sd, "MAX_FILES", 1)
        assert (await request(site)).status == 413
    assert not site.opened
    site.data["a"] = b"x" * len(site.data["a"])
    assert (await request(site)).status == 409
    site.files[0]["hash"] = hashlib.sha256(site.data["a"]).hexdigest()
    assert (await request(site)).status == 422


async def test_busy_cancel_and_disconnect_release_files(site, monkeypatch):
    from starlette.requests import ClientDisconnect

    files = []
    make = sd.tempfile.TemporaryFile

    def track():
        files.append(make())
        return files[-1]

    monkeypatch.setattr(sd.tempfile, "TemporaryFile", track)
    started = asyncio.Event()

    async def block():
        started.set()
        await asyncio.Event().wait()

    site.hook = block
    running = asyncio.create_task(request(site))
    await asyncio.wait_for(started.wait(), 2)
    assert (await request(site)).status == 429
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert files and all(f.closed for f in files)
    site.hook = None
    with pytest.raises(ClientDisconnect):
        await request(site, disconnect=True)
    assert all(f.closed for f in files)
    assert (await request(site)).status == 200
    assert all(f.closed for f in files)


async def test_timeout_and_storage_failure(site, monkeypatch):
    async def block():
        await asyncio.Event().wait()

    async def fail():
        raise OSError("private object key")

    with monkeypatch.context() as patch:
        patch.setattr(sd, "STAGING_SECONDS", 0.05)
        site.hook = block
        assert (await request(site)).status == 504
    site.hook = fail
    response = await request(site)
    assert response.status == 502
    assert b"private object key" not in response.body
    site.hook = None
    assert (await request(site)).status == 200


async def test_cancel_during_pack_keeps_streams_until_writer_exits(site, monkeypatch):
    from btrixcloud.sd import site_wacz

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finish = threading.Event()
    streams = []

    def pack(sources, output, host, required):
        streams.extend([*sources, output])
        loop.call_soon_threadsafe(started.set)
        finish.wait(3)

    monkeypatch.setattr(site_wacz, "export_site", pack)
    running = asyncio.create_task(request(site))
    try:
        await asyncio.wait_for(started.wait(), 2)
        running.cancel()
        await asyncio.sleep(0)
        assert not running.done()
        assert (await request(site)).status == 429
        assert all(not f.closed for f in streams)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert all(f.closed for f in streams)
