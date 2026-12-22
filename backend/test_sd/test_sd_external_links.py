"""Public downloads reflect current collection membership and visibility."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from btrixcloud.colls import CollectionOps
from btrixcloud.crawls import CrawlOps
from btrixcloud.models import UpdateCrawl
from btrixcloud.utils import dt_now

LINK = {
    "id": "a",
    "label": " Mirror ",
    "url": "https://archive.test/file",
    "code": "1234",
}


@pytest.mark.parametrize(
    "changes",
    [
        {"label": " "},
        {"label": "x" * 41},
        {"url": "file:///example"},
        {"url": "https://"},
        {"code": "1" * 33},
        {"note": "n" * 201},
    ],
)
def test_invalid_external_links(changes):
    with pytest.raises(ValidationError):
        UpdateCrawl(externalLinks=[{**LINK, **changes}])


def test_link_limits_and_clear():
    with pytest.raises(ValidationError):
        UpdateCrawl(externalLinks=[LINK, LINK])
    with pytest.raises(ValidationError):
        UpdateCrawl(externalLinks=[{**LINK, "id": str(i)} for i in range(11)])
    assert UpdateCrawl(externalLinks=[]).model_dump(exclude_unset=True) == {
        "externalLinks": []
    }
    assert not UpdateCrawl(externalLinks=None).model_dump(exclude_unset=True)


@pytest.mark.asyncio
async def test_public_downloads_follow_collection_access_and_membership(mdb):
    org = SimpleNamespace(id=uuid4(), name="Example", enablePublicProfile=True)
    cid = uuid4()
    colls = CollectionOps.__new__(CollectionOps)
    colls.collections = mdb.collections
    colls.crawls = mdb.crawls
    colls.get_collection_crawl_resources = AsyncMock(return_value=([], ["c"], False))
    colls.get_running_updates_count = AsyncMock(return_value=0)
    await mdb.collections.insert_one(
        {
            "_id": cid,
            "oid": org.id,
            "name": "Archive",
            "slug": "archive",
            "access": "public",
        }
    )
    crawls = CrawlOps.__new__(CrawlOps)
    crawls.crawls = mdb.crawls
    crawls.colls = colls
    doc = {
        "oid": org.id,
        "name": "Site",
        "userid": uuid4(),
        "type": "crawl",
        "state": "complete",
        "collectionIds": [cid],
        "started": dt_now(),
        "finished": dt_now(),
    }
    await mdb.crawls.insert_one({**doc, "_id": "c"})
    for n, patch in enumerate(
        [
            {"oid": uuid4()},
            {"collectionIds": []},
            {"deleting": dt_now()},
            {"state": "failed"},
        ]
    ):
        await mdb.crawls.insert_one(
            {**doc, "_id": str(n), "externalLinks": [LINK], **patch}
        )
    await crawls.update_crawl("c", org, UpdateCrawl(externalLinks=[LINK]))

    async def details():
        return await colls.get_public_collection_out(cid, org, {}, allow_unlisted=True)

    result = await details()
    (item,) = result.externalDownloads
    assert (item.crawlId, item.name, item.links[0].label) == ("c", "Site", "Mirror")
    await mdb.crawls.update_one({"_id": "c"}, {"$set": {"collectionIds": []}})
    assert not (await details()).externalDownloads
    await mdb.crawls.update_one({"_id": "c"}, {"$set": {"collectionIds": [cid]}})
    await mdb.collections.update_one({"_id": cid}, {"$set": {"access": "unlisted"}})
    assert not (await details()).externalDownloads
    await mdb.collections.update_one({"_id": cid}, {"$set": {"access": "private"}})
    with pytest.raises(HTTPException) as exc:
        await details()
    assert exc.value.status_code == 404
    await crawls.update_crawl("c", org, UpdateCrawl(externalLinks=[]))
    assert not (await mdb.crawls.find_one({"_id": "c"}))["externalLinks"]
