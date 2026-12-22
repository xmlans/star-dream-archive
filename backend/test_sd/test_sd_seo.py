"""Titles, descriptions, status codes and sitemap that crawlers receive."""

import json
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.branding import BrandingStore, BrandingUpdate, IndexHtmlCache
from btrixcloud.sd.seo import SeoPages, pick_text_language, plain_text
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.settings_api import init_sd_settings_api
from test_sd.asgi import make_client

pytestmark = pytest.mark.asyncio
SITE = "https://archive.test"
RAW = (
    "<!doctype html><html data-theme='light'><head><title>x</title>"
    '<meta property="twitter:card" content="summary" /></head>'
    "<body><browsertrix-app></browsertrix-app></body></html>"
)


@pytest_asyncio.fixture
async def site(mdb):
    oid, other = uuid4(), uuid4()
    await mdb.organizations.insert_many(
        [
            {"_id": oid, "name": "Org", "slug": "org", "enablePublicProfile": True},
            {"_id": other, "name": "Quiet Org", "slug": "quiet"},
        ]
    )

    def coll(owner, access, name, slug, **extra):
        return {
            "_id": uuid4(),
            "oid": owner,
            "access": access,
            "name": name,
            "slug": slug,
            "crawlCount": 1,
            "modified": datetime(2026, 12, 1, tzinfo=UTC),
            **extra,
        }

    await mdb.collections.insert_many(
        [
            coll(
                oid,
                "public",
                "News </script><b>",
                "news",
                description="**Old** [pages](https://a.test/) about news",
                thumbnail={"filename": "t"},
                previousSlugs=["old-news"],
            ),
            coll(oid, "public", "Empty", "empty", crawlCount=0),
            coll(oid, "unlisted", "Shared", "shared"),
            coll(oid, "private", "Secret plans", "secret"),
            coll(other, "public", "Quiet", "quiet"),
        ]
    )
    await mdb.sd_media_files.insert_one(
        {
            "_id": "book",
            "oid": oid,
            "kind": "ebook",
            "format": "pdf",
            "size": 5,
            "publication": {"public": True, "title": "A Book", "authors": ["Ann"]},
        }
    )
    branding = BrandingStore(mdb)
    seo = SeoPages(mdb, branding, origin=SITE + "/")
    cache = IndexHtmlCache(branding, fetcher=AsyncMock(return_value=RAW))
    client = make_client(
        init_sd_settings_api,
        mdb,
        SettingsStore(mdb),
        branding,
        AuditLog(mdb),
        superuser=False,
        index_cache=cache,
        seo=seo,
    )

    async def get(path, lang="en"):
        return await client.get(
            "/api/sd/index.html", {"X-SD-Page": path, "Accept-Language": lang}
        )

    return get, client, branding, seo


def canonical(page):
    found = re.findall(r'<link rel="canonical" href="([^"]*)"', page)
    assert len(found) <= 1
    return found[0] if found else None


def schemas(page):
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', page)
    return [json.loads(block) for block in blocks]


async def test_home_follows_the_browser_language(site):
    get, *_ = site
    english = (await get("/")).text
    chinese = (await get("/", "zh-CN,zh;q=0.9,en;q=0.8")).text
    assert "<title>星梦档案馆 - Web archive, e-books" in english
    assert "<title>星梦档案馆 - 网页存档" in chinese
    assert '<html lang="en" ' in english and '<html lang="zh-Hans" ' in chinese
    assert canonical(english) == canonical(chinese) == SITE + "/"
    assert schemas(english)[0]["@type"] == "WebSite"
    assert "noindex" not in english
    assert english.count("twitter:card") == 1
    # The default intro is for visitors; search results need a real description
    assert 'name="description" content="搜索和回放已保存的网页' in chinese


async def test_public_collection(site):
    get, *_ = site
    response = await get("/explore/org/collections/news/about?x=1")
    page = response.text
    assert response.status_code == 200
    assert "<title>News &lt;/script&gt;&lt;b&gt; - 星梦档案馆</title>" in page
    assert 'name="description" content="Old pages about news"' in page
    assert canonical(page) == SITE + "/explore/org/collections/news"
    image = SITE + "/api/public/orgs/org/collections/news/thumbnail"
    assert f'property="og:image" content="{image}"' in page
    collection, trail = schemas(page)
    assert collection["name"] == "News </script><b>"
    assert collection["dateModified"] == "2026-12-01"
    assert [step["name"] for step in trail["itemListElement"]] == [
        "星梦档案馆",
        "Org",
        "News </script><b>",
    ]
    old = (await get("/explore/org/collections/old-news")).text
    assert canonical(old) == SITE + "/explore/org/collections/news"


async def test_hidden_pages_look_the_same_as_missing_ones(site):
    get, *_ = site
    pages = [
        await get(path)
        for path in (
            "/explore/org/collections/secret",
            "/explore/org/collections/nothing",
            "/explore/nobody/collections/news",
            "/explore/quiet",
            "/explore/nobody",
            "/no-such-page",
        )
    ]
    assert {page.status_code for page in pages} == {404}
    assert len({page.text for page in pages}) == 1
    assert "noindex" in pages[0].text and "Secret" not in pages[0].text
    assert "<browsertrix-app>" in pages[0].text


async def test_pages_kept_out_of_search_results(site):
    get, *_ = site
    for path in (
        "/log-in",
        "/orgs/org/dashboard",
        "/admin/storage",
        "/search?q=a",
        "/collections?q=a",
        "/library?kind=ebook&q=a",
        "/collections?page=9",
        "/explore/org/collections/shared",
    ):
        response = await get(path)
        assert response.status_code == 200, path
        assert '<meta name="robots" content="noindex" />' in response.text, path
    for path in ("/search", "/guide/", "/collections", "/library", "/explore/org"):
        response = await get(path)
        assert response.status_code == 200, path
        assert "noindex" not in response.text, path


async def test_lists_are_readable_without_javascript(site):
    get, *_ = site
    page = (await get("/collections")).text
    assert 'href="/explore/org/collections/news"' in page
    assert 'href="/explore/quiet/collections/quiet"' in page
    assert "Secret" not in page and "Shared" not in page
    books = (await get("/library")).text
    assert "A Book – Ann" in books
    assert canonical(books) == SITE + "/library?kind=ebook"


async def test_long_lists_link_to_the_next_page(site, mdb):
    get, _, _, seo = site
    seo.clock = lambda: float("inf")
    org = await mdb.organizations.find_one({"slug": "org"})
    await mdb.collections.insert_many(
        [
            {
                "_id": uuid4(),
                "oid": org["_id"],
                "access": "public",
                "name": f"C{n}",
                "slug": f"c{n}",
                "modified": datetime(2026, 1, 1, tzinfo=UTC),
            }
            for n in range(20)
        ]
    )
    first = (await get("/collections")).text
    second = (await get("/collections?page=2")).text
    assert 'href="/collections?page=2"' in first
    assert "(page 2)" in second and canonical(second) == SITE + "/collections?page=2"
    assert 'href="/collections?page=3"' not in second


async def test_sitemap_lists_only_public_pages(site):
    _, client, branding, seo = site
    response = await client.get("/api/sd/sitemap.xml")
    names = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    found = [e.text for e in ET.fromstring(response.text).iterfind(".//s:loc", names)]
    assert sorted(found) == sorted(
        SITE + path
        for path in (
            "/",
            "/collections",
            "/search",
            "/guide",
            "/library?kind=ebook",
            "/explore/org",
            "/explore/org/collections/news",
            "/explore/quiet/collections/quiet",
        )
    )
    no_address = SeoPages(seo.mdb, branding, origin="")
    assert await no_address.sitemap() is None


async def test_page_still_opens_when_the_lookup_fails(site):
    get, _, _, seo = site
    seo.find = AsyncMock(side_effect=RuntimeError("database"))
    response = await get("/collections")
    assert response.status_code == 200
    assert "<title>星梦档案馆</title>" in response.text


async def test_no_canonical_address_when_nginx_sends_none(site):
    _, client, *_ = site
    page = (await client.get("/api/sd/index.html")).text
    assert canonical(page) is None and "noindex" not in page


async def test_login_homepage_is_not_indexed(site, mdb):
    get, _, branding, _ = site
    await branding.update_branding(BrandingUpdate(homepage="login"), mdb)
    assert "noindex" in (await get("/")).text


async def test_language_and_text_helpers():
    assert pick_text_language("") == "en"
    assert pick_text_language("ja,zh-TW;q=0.8,en;q=0.5") == "zh"
    assert pick_text_language("zh;q=0.5,en-GB") == "en"
    assert pick_text_language("de, zh;q=0.9") == "en"
    assert pick_text_language("zh;q=bad") == "en"
    assert plain_text("# Title\n\n- one ![x](y) `two`") == "Title one two"
    assert len(plain_text("字" * 500)) == 160


async def test_the_reader_is_named_after_the_book(site, mdb):
    get, *_ = site
    ident = uuid4()
    book = {
        "_id": ident,
        "kind": "ebook",
        "format": "epub",
        "size": 5,
        "publication": {"public": True, "title": "Sea <b>", "description": "Waves"},
    }
    await mdb.sd_media_files.insert_one(book)
    response = await get(f"/library/read/{ident}")
    assert response.status_code == 200
    assert "<title>Sea &lt;b&gt; - 星梦档案馆</title>" in response.text
    assert canonical(response.text) == f"{SITE}/library/read/{ident}"
    await mdb.sd_media_files.update_one(
        {"_id": ident}, {"$set": {"publication.public": False}}
    )
    assert (await get(f"/library/read/{ident}")).status_code == 404
