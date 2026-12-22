"""Collection covers: page screenshots and the user's own pictures."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from btrixcloud.colls import THUMBNAIL_MAX_SIZE, CollectionOps
from btrixcloud.models import Collection, StorageRef
from btrixcloud.orgs import OrgOps
from btrixcloud.sd.cover_image import (
    NOT_AN_IMAGE,
    TOO_LARGE,
    detect_image,
    read_cover,
)

from .conftest import get_bytes

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 60
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 90
PAGE = {
    "source_url": "https://example.com/",
    "source_ts": datetime(2026, 1, 1, tzinfo=UTC),
    "source_page_id": uuid4(),
}


async def chunks(data: bytes, size: int = 7):
    for i in range(0, len(data), size):
        yield data[i : i + size]


@pytest.mark.parametrize(
    "data, expected",
    [
        (JPEG, ("image/jpeg", ".jpg")),
        (PNG, ("image/png", ".png")),
        (b"GIF89a..", ("image/gif", ".gif")),
        (b"RIFF\x10\x00\x00\x00WEBPVP8 ", ("image/webp", ".webp")),
        (b"\x00\x00\x00\x1cftypavif", ("image/avif", ".avif")),
        (b"RIFF\x10\x00\x00\x00WAVEfmt ", None),
        (b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", None),
        (b"<!doctype html><script>alert(1)</script>", None),
        (b"", None),
    ],
)
def test_detect_image(data, expected):
    assert detect_image(data) == expected


@pytest.mark.asyncio
async def test_read_cover_stops_at_the_limit():
    read = 0

    async def endless():
        nonlocal read
        while True:
            read += 1
            yield JPEG

    with pytest.raises(HTTPException) as err:
        await read_cover(endless(), len(JPEG) * 3)
    assert err.value.detail == TOO_LARGE and read == 4
    assert await read_cover(chunks(JPEG), len(JPEG)) == (JPEG, "image/jpeg", ".jpg")


@pytest_asyncio.fixture
async def site(mdb, sd_ops):
    oid, coll_id = uuid4(), uuid4()
    await sd_ops.registry.refresh()
    await mdb.organizations.insert_one({"_id": oid})
    await mdb.collections.insert_one(
        Collection(id=coll_id, oid=oid, name="News", slug="news").to_dict()
    )
    org = SimpleNamespace(id=oid, storage=StorageRef(name="default"), customStorages={})
    org.storageReplicas = []
    orgs = SimpleNamespace(orgs=mdb.organizations)
    orgs.inc_org_bytes_stored_field = lambda *args: OrgOps.inc_org_bytes_stored_field(
        orgs, *args
    )
    ops = CollectionOps(mdb, orgs, sd_ops, None, None, None)
    user = SimpleNamespace(id=uuid4(), name="Admin")

    async def upload(data, filename="cover.png", **source):
        await ops.upload_thumbnail_stream(
            chunks(data), filename, coll_id, org, user, **source
        )
        return await mdb.collections.find_one({"_id": coll_id})

    async def stored():
        return (await mdb.organizations.find_one({"_id": oid})).get("bytesStored", 0)

    return SimpleNamespace(
        upload=upload, stored=stored, coll=coll_id, collections=mdb.collections
    )


@pytest.mark.asyncio
async def test_own_picture_replaces_a_page_screenshot(site, s3_bucket):
    coll = await site.upload(JPEG, "page.jpeg", **PAGE)
    assert coll["thumbnailSource"]["url"] == "https://example.com/"
    first = coll["thumbnail"]["filename"]

    # The type and the extension come from the content, not from the name
    coll = await site.upload(PNG, "x.html")
    cover = coll["thumbnail"]
    assert coll["thumbnailSource"] is None
    assert cover["mime"] == "image/png" and cover["size"] == len(PNG)
    assert cover["filename"].endswith(".png")
    assert await get_bytes(s3_bucket, cover["filename"]) == PNG
    assert await get_bytes(s3_bucket, first) is None
    assert await site.stored() == len(PNG)

    coll = await site.upload(JPEG, "page.jpeg", **PAGE)
    assert coll["thumbnailSource"]["urlPageId"] == PAGE["source_page_id"]
    assert await site.stored() == len(JPEG)


@pytest.mark.parametrize(
    "data, detail",
    [
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", NOT_AN_IMAGE),
        (b"", NOT_AN_IMAGE),
        (PNG + b"p" * THUMBNAIL_MAX_SIZE, TOO_LARGE),
    ],
    ids=["svg", "empty", "too large"],
)
@pytest.mark.asyncio
async def test_refused_picture_keeps_the_cover(site, s3_bucket, data, detail):
    before = await site.upload(JPEG, "page.jpeg", **PAGE)
    with pytest.raises(HTTPException) as err:
        await site.upload(data)
    assert err.value.status_code == 400 and err.value.detail == detail
    assert await site.collections.find_one({"_id": site.coll}) == before
    assert await get_bytes(s3_bucket, before["thumbnail"]["filename"]) == JPEG
    assert await site.stored() == len(JPEG)
