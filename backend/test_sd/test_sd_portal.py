"""Portal integration against a temporary local MongoDB database."""

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import APIRouter, FastAPI
from pymongo.errors import ExecutionTimeout

from btrixcloud.colls import CollectionOps
from btrixcloud.models import UpdateColl
from btrixcloud.sd import portal
from btrixcloud.sd.branding import BrandingStore
from btrixcloud.sd.indexes import create_sd_indexes
from btrixcloud.sd.migrations.sd_0004_public_captures import Migration
from btrixcloud.sd.portal_api import init_portal_api
from test_sd.asgi import AsgiClient

pytestmark = pytest.mark.asyncio
BASE = "/api/sd/public/"
URL = "https://example.org/A?b=2&a=1"


@pytest_asyncio.fixture
async def site(mdb):
    await Migration().migrate_up(mdb)
    await Migration().migrate_up(mdb)
    await create_sd_indexes(mdb)
    oid, public, hidden, other = uuid4(), uuid4(), uuid4(), uuid4()
    await mdb.organizations.insert_one({"_id": oid, "name": "Archive", "slug": "org"})
    for ident, owner, access, name in [
        (public, oid, "public", "Alpha"),
        (hidden, oid, "unlisted", "Hidden"),
        (other, uuid4(), "public", "Other"),
    ]:
        await mdb.collections.insert_one(
            {
                "_id": ident,
                "oid": owner,
                "access": access,
                "name": name,
                "slug": name.lower(),
                "privateData": "secret",
            }
        )
    await mdb.crawls.insert_one(
        {
            "_id": "c",
            "oid": oid,
            "state": "complete",
            "collectionIds": [public, hidden, other],
            "externalLinks": [{"label": "Mirror", "url": "https://mirror.test/"}],
        }
    )
    await mdb.pages.insert_one(
        {
            "_id": uuid4(),
            "oid": oid,
            "crawl_id": "c",
            "url": "http://WWW.Example.org:80/A?b=2&a=1#frag",
            "ts": datetime(2024, 5, 1, tzinfo=UTC),
            "title": "Archive 星梦档案",
            "notes": ["secret"],
        }
    )
    store = BrandingStore(mdb)
    await store.coll.insert_one(
        {"_id": "branding", "portalFeaturedCollections": [hidden, public]}
    )
    app = FastAPI()
    router = APIRouter()
    init_portal_api(router, mdb, store)
    app.include_router(router, prefix="/api")
    ctx = SimpleNamespace(mdb=mdb)
    await portal.refresh_portal(ctx)
    return SimpleNamespace(
        api=AsgiClient(app), ctx=ctx, oid=oid, coll=public, other=other, hidden=hidden
    )


async def get(site, route, **params):
    response = await site.api.get(BASE + route + "?" + urlencode(params))
    assert response.status_code == 200, response.text
    assert "secret" not in response.text and "Hidden" not in response.text
    return response.json()


async def test_live_access_and_removal(mdb, site):
    snapshot = await mdb[portal.CAPTURES].find_one()
    assert snapshot["collIds"] == [site.coll] and snapshot["urlKey"] == URL
    data = await get(site, "captures", url=URL)
    assert data["years"] == [{"year": 2024, "count": 1}]
    assert data["items"][0]["collIds"] == [str(site.coll)]
    assert data["items"][0]["externalLinks"][0]["label"] == "Mirror"
    assert (await get(site, "captures", url="https://example.org/A?a=1&b=2"))[
        "total"
    ] == 0
    assert (
        await get(site, "captures", url="https://example.org/", prefix=1, year=2023)
    )["total"] == 0
    assert (
        await get(site, "captures", url="https://example.org/", prefix=1, year=2024)
    )["total"] == 1
    assert (await get(site, "search", q="Archive"))["total"] == 1
    assert (await get(site, "search", q="星梦"))["total"] == 1
    assert (await get(site, "portal"))["featuredCollections"][0]["name"] == "Alpha"
    assert (await get(site, "collections", org="org", q="alp"))["total"] == 1
    for access in ("private", "unlisted"):
        await mdb.collections.update_one(
            {"_id": site.coll}, {"$set": {"access": access}}
        )
        assert (await get(site, "captures", url=URL))["years"] == []
        assert (await get(site, "search", q="Archive"))["total"] == 0
        assert (await get(site, "portal"))["featuredCollections"] == []
        assert (await get(site, "collections"))["total"] == 0
    await portal.mark_collection(mdb, site.coll)
    await portal.refresh_portal(site.ctx)
    await portal.refresh_portal(site.ctx)
    assert await mdb[portal.CAPTURES].count_documents({}) == 0


async def test_custom_cover_is_flagged_without_exposing_storage(mdb, site):
    assert (await get(site, "collections"))["items"][0]["hasThumbnail"] is False
    await mdb.collections.update_one(
        {"_id": site.coll}, {"$set": {"thumbnail": {"filename": "secret/cover.png"}}}
    )
    card = (await get(site, "portal"))["featuredCollections"][0]
    assert card["hasThumbnail"] is True and "thumbnail" not in card


async def test_public_totals_deduplicate_and_recheck_visibility(mdb, site):
    second = uuid4()
    await mdb.collections.insert_one(
        {
            "_id": second,
            "oid": site.oid,
            "access": "public",
            "name": "Beta",
            "allowPublicDownload": False,
        }
    )
    await mdb.crawls.update_one(
        {"_id": "c"},
        {
            "$addToSet": {"collectionIds": second},
            "$set": {"pageCount": 3, "fileSize": 2048},
        },
    )
    item = {
        "oid": site.oid,
        "collectionIds": [second],
        "type": "upload",
        "state": "complete",
        "pageCount": 2,
    }
    await mdb.crawls.insert_many(
        [
            {**item, "files": [{"size": 10}, {"size": 20}]},
            {**item, "state": "failed", "fileSize": 5000},
            {**item, "deleted": True, "fileSize": 5000},
            {**item, "deleting": True, "fileSize": 5000},
            {**item, "collectionIds": [site.hidden], "fileSize": 5000},
            {**item, "collectionIds": [site.other], "fileSize": 5000},
            {
                **item,
                "oid": (await mdb.collections.find_one({"_id": site.other}))["oid"],
                "collectionIds": [site.other],
                "fileSize": 5000,
            },
        ]
    )
    empty = {"items": 0, "pages": 0, "bytes": 0}
    crawl = {"items": 1, "pages": 3, "bytes": 2048}
    assert (await get(site, "portal"))["stats"] == {
        "collections": 2,
        "downloadable": 1,
        "byType": {"crawl": crawl, "upload": {"items": 1, "pages": 2, "bytes": 30}},
        "pages": 5,
        "bytes": 2078,
    }
    await mdb.collections.update_one({"_id": second}, {"$set": {"access": "private"}})
    assert (await get(site, "portal"))["stats"] == {
        "collections": 1,
        "downloadable": 1,
        "byType": {"crawl": crawl, "upload": empty},
        "pages": 3,
        "bytes": 2048,
    }
    await mdb.organizations.delete_one({"_id": site.oid})
    assert (await get(site, "portal"))["stats"] == {
        "collections": 0,
        "downloadable": 0,
        "byType": {"crawl": empty, "upload": empty},
        "pages": 0,
        "bytes": 0,
    }


async def test_slow_totals_keep_featured_collections(mdb, site, monkeypatch):
    original = type(mdb.crawls).aggregate

    def slow(collection, *args, **kwargs):
        if collection.name == "crawls":
            raise ExecutionTimeout("slow")
        return original(collection, *args, **kwargs)

    monkeypatch.setattr(type(mdb.crawls), "aggregate", slow)
    home = await get(site, "portal")
    assert home["stats"] == {
        "collections": 1,
        "downloadable": 1,
        "pages": None,
        "bytes": None,
        "byType": None,
    }
    assert home["featuredCollections"][0]["name"] == "Alpha"


async def test_reindex_and_queue_revision(mdb, site, monkeypatch):
    await mdb.pages.delete_many({})
    assert (await get(site, "captures", url=URL))["total"] == 0
    await portal.mark_crawls(mdb, ["c"])
    rebuild = portal.rebuild_crawl

    async def concurrent(db, cid):
        await rebuild(db, cid)
        await portal.mark_crawls(db, [cid])

    monkeypatch.setattr(portal, "rebuild_crawl", concurrent)
    await portal.refresh_portal(site.ctx)
    assert await mdb[portal.CAPTURES].count_documents({}) == 0
    assert await mdb[portal.QUEUE].count_documents({}) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"collectionIds": []},
        {"oid": uuid4()},
        {"state": "failed"},
        {"deleted": True},
        {"deleting": True},
    ],
)
async def test_stale_membership(mdb, site, change):
    await mdb.crawls.update_one({"_id": "c"}, {"$set": change})
    assert (await get(site, "captures", url=URL))["total"] == 0
    await portal.mark_crawls(mdb, ["c"])
    await portal.refresh_portal(site.ctx)
    assert await mdb[portal.CAPTURES].count_documents({}) == 0


async def test_pagination_and_missing_title(mdb, site):
    await mdb.pages.insert_many(
        [
            {
                "_id": uuid4(),
                "oid": site.oid,
                "crawl_id": "c",
                "url": URL,
                "ts": datetime(2025, 1, 1, tzinfo=UTC),
                **({"title": "Archive"} if n else {}),
            }
            for n in range(101)
        ]
    )
    await portal.mark_crawls(mdb, ["c"])
    await portal.refresh_portal(site.ctx)
    captures = await get(site, "captures", url=URL, page=2)
    assert captures["total"] == 102 and len(captures["items"]) == 2
    assert len((await get(site, "search", q="Archive", page=6))["items"]) == 1


async def test_limits(site, monkeypatch):
    monkeypatch.setattr(
        "btrixcloud.sd.portal_api.time", SimpleNamespace(monotonic=lambda: 10)
    )
    for _ in range(60):
        assert (
            await site.api.get(BASE + "captures?url=mailto:test")
        ).status_code == 400
    assert (await site.api.get(BASE + "portal")).status_code == 429
    monkeypatch.setattr(
        "btrixcloud.sd.portal_api.time", SimpleNamespace(monotonic=lambda: 11)
    )
    assert (await site.api.get(BASE + "portal")).status_code == 200


async def test_actual_access_change_and_nightly_repair(site, mdb):
    await mdb[portal.CAPTURES].drop_indexes()
    await create_sd_indexes(mdb)
    assert (await get(site, "search", q="Archive"))["total"] == 1
    ops = SimpleNamespace(mdb=mdb, collections=mdb.collections)
    org = SimpleNamespace(id=site.oid)
    for access, expected in (("private", 0), ("public", 1)):
        await CollectionOps.update_collection(
            ops, site.coll, org, UpdateColl(access=access)
        )
        await portal.refresh_portal(site.ctx)
        await portal.refresh_portal(site.ctx)
        assert await mdb[portal.CAPTURES].count_documents({}) == expected
        assert (await get(site, "captures", url=URL))["total"] == expected
    await mdb.crawls.delete_one({"_id": "c"})
    await mdb.sd_worker_state.delete_one({"_id": "portal-reconcile"})
    await portal.refresh_portal(site.ctx)
    assert await mdb[portal.CAPTURES].count_documents({}) == 0


async def test_library_search_across_web_ebooks_and_audiobooks(mdb, site):
    blank = await site.api.get(BASE + "library-search?q=%20%20")
    assert blank.status_code == 400 and blank.json()["detail"] == "empty_search"

    def media_doc(
        *,
        kind: str,
        fmt: str,
        title: str,
        authors: list[str],
        public: bool = True,
        allow_download: bool = False,
        retiring: bool = False,
        size: int = 123,
        oid=site.oid,
    ):
        fid = uuid4()
        return {
            "_id": fid,
            "oid": oid,
            "kind": kind,
            "format": fmt,
            "filename": f"{oid}/media/{fid.hex}",
            "size": size,
            "hash": hashlib.sha256(fid.bytes).hexdigest(),
            "storage": {"name": "default", "custom": False},
            "sync": {"sourceKind": "calibre", "sourceId": "s1", "sourceKey": "k"},
            "publication": {
                "title": title,
                "authors": authors,
                "description": "desc",
                "public": public,
                "allowDownload": allow_download,
            },
            **({"retiring": True} if retiring else {}),
        }

    await mdb.sd_media_files.insert_many(
        [
            media_doc(
                kind="ebook",
                fmt="pdf",
                title="Archive Guidebook",
                authors=["Alice"],
                allow_download=True,
            ),
            media_doc(
                kind="ebook",
                fmt="epub",
                title="星梦电子书",
                authors=["张三"],
            ),
            media_doc(
                kind="audiobook",
                fmt="mp3",
                title="Oral History",
                authors=["Archive Team"],
            ),
            media_doc(
                kind="audiobook",
                fmt="m4b",
                title="星梦有声书",
                authors=["李四"],
            ),
            # Must never appear in public results:
            media_doc(
                kind="ebook",
                fmt="pdf",
                title="Archive Secret",
                authors=["Alice"],
                public=False,
            ),
            media_doc(
                kind="ebook",
                fmt="pdf",
                title="Archive Retiring",
                authors=["Alice"],
                retiring=True,
            ),
            media_doc(
                kind="audiobook",
                fmt="mp3",
                title="Archive Empty",
                authors=["Alice"],
                size=0,
            ),
            media_doc(
                kind="ebook",
                fmt="pdf",
                title="Archive Orphan",
                authors=["Alice"],
                oid=uuid4(),
            ),
        ]
    )

    ascii_res = await get(site, "library-search", q="  Archive  ", limit=5)
    assert ascii_res["q"] == "Archive"
    assert ascii_res["limit"] == 5
    assert ascii_res["total"] == 3
    assert ascii_res["web"]["total"] == 1
    assert ascii_res["ebook"]["total"] == 1
    assert ascii_res["audiobook"]["total"] == 1
    assert ascii_res["ebook"]["items"][0]["title"] == "Archive Guidebook"
    assert ascii_res["ebook"]["items"][0]["allowDownload"] is True
    assert set(ascii_res["ebook"]["items"][0]) == {
        "id",
        "title",
        "authors",
        "description",
        "format",
        "size",
        "orgName",
        "allowDownload",
    }
    assert ascii_res["audiobook"]["items"][0]["title"] == "Oral History"

    zh_res = await get(site, "library-search", q="星梦")
    assert zh_res["total"] == 3
    assert zh_res["web"]["total"] == 1
    assert zh_res["ebook"]["items"][0]["title"] == "星梦电子书"
    assert zh_res["audiobook"]["items"][0]["title"] == "星梦有声书"

    regex_res = await get(site, "library-search", q=".*")
    assert regex_res["total"] == 0

    # Hiding the web collection immediately hides web hits while preserving media hits.
    await mdb.collections.update_one(
        {"_id": site.coll}, {"$set": {"access": "private"}}
    )
    after_hide = await get(site, "library-search", q="Archive")
    assert after_hide["web"]["total"] == 0
    assert after_hide["total"] == 2
