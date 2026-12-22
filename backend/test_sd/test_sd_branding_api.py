"""Branding, page metadata and settings using temporary MongoDB collections."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import pytest_asyncio

from btrixcloud.operator.crawls import POD, CrawlOperator
from btrixcloud.sd.audit import AuditLog
from btrixcloud.sd.branding import BrandingStore, IndexHtmlCache
from btrixcloud.sd.settings import SettingsStore
from btrixcloud.sd.settings_api import init_sd_settings_api
from test_sd.asgi import make_client

pytestmark = pytest.mark.asyncio
BRAND = "/api/sd/branding"
INDEX = "/api/sd/index.html"
SETTINGS = "/api/sd/settings"


@pytest_asyncio.fixture
async def api(mdb):
    branding = BrandingStore(mdb)
    fetch = AsyncMock(
        return_value="<html><head><title>Old</title></head><body>app</body></html>"
    )
    cache = IndexHtmlCache(branding, fetcher=fetch)
    args = (init_sd_settings_api, mdb, SettingsStore(mdb), branding, AuditLog(mdb))
    admin = make_client(*args, index_cache=cache)
    guest = make_client(*args, index_cache=cache, superuser=False)
    return admin, guest, branding, fetch


async def test_branding_live_metadata_and_assets(api, mdb):
    admin, guest, branding, fetch = api
    assert (await guest.get(BRAND)).status_code == 200
    assert (await guest.request("PUT", BRAND, {"siteName": "no"})).status_code == 403
    assert "星梦档案馆" in (await guest.get(INDEX)).text
    assert "星梦档案馆" in (await guest.get(INDEX)).text
    fetch.assert_awaited_once()
    response = await admin.request(
        "PUT", BRAND, {"siteName": "A & B", "description": "<Archive>"}
    )
    assert response.status_code == 200
    page = (await guest.get(INDEX)).text
    assert "<title>A &amp; B</title>" in page
    assert 'property="og:title" content="A &amp; B"' in page
    assert "&lt;Archive&gt;" in page and "<Archive>" not in page
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
    saved = await branding.upload_asset("favicon", svg, "image/svg+xml")
    assert saved.faviconHash
    assert (await guest.get(BRAND + "/favicon")).text == svg.decode()
    assert saved.faviconHash in (await guest.get(INDEX)).text
    assert (await guest.request("DELETE", BRAND + "/favicon")).status_code == 403
    assert (await admin.request("DELETE", BRAND + "/favicon")).status_code == 200
    assert saved.faviconHash not in (await guest.get(INDEX)).text
    assert (await guest.get(BRAND + "/favicon")).status_code == 404
    assert await mdb.sd_audit_log.count_documents({"action": "branding.update"}) == 1


async def test_featured_collections_must_be_public(api, mdb):
    admin, _, _, _ = api
    cid = uuid4()
    payload = {"portalFeaturedCollections": [str(cid)]}
    await mdb.collections.insert_one({"_id": cid, "access": "unlisted"})
    assert (await admin.request("PUT", BRAND, payload)).status_code == 400
    await mdb.collections.update_one({"_id": cid}, {"$set": {"access": "public"}})
    assert (await admin.request("PUT", BRAND, payload)).json()[
        "portalFeaturedCollections"
    ] == [str(cid)]


async def test_settings_partial_update_and_access(api, mdb):
    admin, guest, _, _ = api
    assert (await guest.get(SETTINGS)).status_code == 403
    data = {"scheduler": {"globalMaxConcurrent": 5}}
    assert (await guest.request("PUT", SETTINGS, data)).status_code == 403
    before = (await admin.get(SETTINGS)).json()
    updated = (await admin.request("PUT", SETTINGS, data)).json()
    assert updated["scheduler"]["globalMaxConcurrent"] == 5
    assert updated["storage"] == before["storage"]
    assert (await admin.get(SETTINGS)).json() == updated
    for payload in (
        {"scheduler": {"leaseSeconds": 1}},
        {"storage": None},
        {"unknown": {}},
    ):
        assert (await admin.request("PUT", SETTINGS, payload)).status_code == 422
    assert await mdb.sd_audit_log.count_documents({"action": "settings.update"}) == 1


async def test_crawler_request_overrides_and_helm_fallback(api, mdb):
    admin, *_ = api
    operator = CrawlOperator.__new__(CrawlOperator)
    operator.storage_ops = SimpleNamespace(sd_settings=SettingsStore(mdb, ttl=0))
    operator.k8s = SimpleNamespace(
        max_crawler_memory_size=2**31,
        enable_auto_resize=False,
        compute_for_num_browsers=Mock(return_value=(2**29, 0.25)),
    )
    operator.load_from_yaml = lambda name, params: params
    pod = SimpleNamespace(
        lastWorkers=0, sizePending=0, newCpu=None, newMemory=None, newStorage=None
    )
    status = SimpleNamespace(desiredScale=1, podStatus={"crawl-test-0": pod})

    async def render(**changes):
        response = await admin.request("PUT", SETTINGS, {"crawlerResources": changes})
        assert response.status_code == 200
        params = {"id": "test", "crawler_workers": 2}
        await operator._crawler_resource_overrides(params)
        return operator._load_crawler(params, 0, 1, status, {POD: {}}, False, False)

    result = await render(k8sCrawlerCpu="750m", k8sCrawlerMemory="1Gi")
    assert (result["cpu"], result["memory"]) == (0.75, 2**30)
    assert (await render(k8sCrawlerMemory="8Gi"))["memory"] == 2**31
    pod.newCpu = 1.0
    assert (await render(k8sCrawlerCpu="1m"))["cpu"] == 1.0
    pod.newCpu = None
    fallback = await render(k8sCrawlerCpu=None, k8sCrawlerMemory="")
    assert (fallback["cpu"], fallback["memory"]) == (0.25, 2**29)
    for key, value in (
        ("k8sCrawlerCpu", "invalid"),
        ("k8sCrawlerCpu", "NaN"),
        ("k8sCrawlerMemory", "0.5"),
        ("k8sCrawlerMemory", "-1Gi"),
    ):
        assert (
            await admin.request("PUT", SETTINGS, {"crawlerResources": {key: value}})
        ).status_code == 422
